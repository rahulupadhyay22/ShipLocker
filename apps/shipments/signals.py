"""
Django signals for automatic shipment tracking updates.

When a tracking number is added to a shipment, automatically fetch
the latest tracking status from the carrier API.
"""

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone
import logging

from .models import Shipment, ShipmentDocument, TrackingEvent

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=ShipmentDocument)
def delete_document_from_storage(sender, instance, **kwargs):
    """Also fires when a Shipment is deleted and cascades to its documents.

    Skips the physical file if an Invoice still references the same path --
    Invoice.pdf_document_url is a durable financial record and must survive
    deletion of the ShipmentDocument row that happens to point at it too.
    """
    from apps.accounts.services import delete_storage_file
    from apps.payments.models import Invoice

    if Invoice.objects.filter(pdf_document_url=instance.document_url).exists():
        return

    delete_storage_file('invoices', instance.document_url)


@receiver(pre_save, sender=Shipment)
def store_original_values(sender, instance, **kwargs):
    """Remember the stored tracking number and payment status on the instance
    being saved, to detect real changes in post_save. (Module-level dicts
    keyed by pk were shared across threads and only cleaned up on a change,
    so they grew for the life of each worker.)"""
    row = (Shipment.objects.filter(pk=instance.pk)
           .values('tracking_number', 'payment_status').first() if instance.pk else None) or {}
    instance._original_tracking_number = row.get('tracking_number') or ''
    instance._original_payment_status = row.get('payment_status') or ''


@receiver(post_save, sender=Shipment)
def sync_tracking_on_number_change(sender, instance, created, **kwargs):
    """
    Automatically sync tracking when:
    1. A new tracking number is added
    2. The tracking number is changed
    """
    from .services.carrier_factory import CarrierFactory

    # Skip if no tracking number
    if not instance.tracking_number:
        return
    
    # Skip if carrier not supported
    if not CarrierFactory.is_supported(instance.carrier):
        logger.info(f"Carrier {instance.carrier} not supported for auto-sync")
        return
    
    # Check if tracking number changed
    original_tracking = getattr(instance, '_original_tracking_number', '')
    
    if instance.tracking_number == original_tracking:
        # No change in tracking number
        return
    
    # The carrier call (up to 10s) runs after the save commits: inside the
    # admin's transaction it held the shipment's row lock for the whole call.
    pk, carrier, tracking_number = instance.pk, instance.carrier, instance.tracking_number
    transaction.on_commit(lambda: _sync_tracking_now(pk, carrier, tracking_number))


def _sync_tracking_now(pk, carrier, tracking_number):
    from .services.carrier_factory import CarrierFactory, should_apply_carrier_status

    instance = Shipment.objects.filter(pk=pk, tracking_number=tracking_number).first()
    if instance is None:
        return  # deleted, or the tracking number changed again meanwhile
    logger.info(f"Auto-syncing tracking for shipment {pk} ({tracking_number})")

    try:
        # Get tracking info from carrier
        result = CarrierFactory.track_shipment(
            carrier,
            tracking_number
        )
        
        if not result or not result.success:
            logger.warning(f"Could not track {instance.tracking_number}: {result.error if result else 'Unknown error'}")
            return
        
        # Update status if we got a valid one
        if should_apply_carrier_status(instance.status, result.status):
            # Use update() to avoid triggering signal again
            Shipment.objects.filter(pk=instance.pk).update(
                status=result.status
            )
            logger.info(f"Updated shipment {instance.id} status to {result.status}")
            
            # Update timestamps
            if result.status == 'delivered':
                Shipment.objects.filter(pk=instance.pk, delivered_at__isnull=True).update(
                    delivered_at=result.timestamp or timezone.now()
                )
        
        # Save tracking events
        for event in result.events:
            # Check if we already have this event
            existing = TrackingEvent.objects.filter(
                shipment=instance,
                status=event.get('status', ''),
                event_timestamp=event.get('timestamp'),
            ).exists()
            
            if not existing:
                TrackingEvent.objects.create(
                    shipment=instance,
                    status=event.get('status', ''),
                    description=event.get('description', ''),
                    location=event.get('location', ''),
                    event_timestamp=event.get('timestamp'),
                    raw_data=event,
                )
        
        logger.info(f"Saved {len(result.events)} tracking events for shipment {instance.id}")
        
    except Exception:
        logger.exception(f"Error auto-syncing tracking for {instance.id}")




@receiver(post_save, sender=Shipment)
def generate_invoice_on_paid(sender, instance, created, **kwargs):
    """Generate the GST invoice once a shipment's payment_status transitions
    into 'paid'. Deliberately thin — all the real work is InvoiceService's
    job. A failure here must never raise out of the payment-verification
    request; it's logged loudly and a manual admin action exists as backstop."""
    was = getattr(instance, '_original_payment_status', '')

    if created or was == 'paid' or instance.payment_status != 'paid':
        return

    from apps.payments.services import InvoiceService

    try:
        InvoiceService.generate_for_shipment(instance, paid_at=instance.paid_at or timezone.now())
    except Exception:
        logger.exception(f"Invoice generation failed for shipment {instance.pk}")
