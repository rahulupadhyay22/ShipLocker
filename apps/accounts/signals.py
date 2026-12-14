from functools import partial

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import KYCDocument


@receiver(post_delete, sender=KYCDocument)
def delete_kyc_document_from_storage(sender, instance, **kwargs):
    from .services import delete_storage_file
    # After commit, not now: if the surrounding transaction rolls back
    # (e.g. account deletion failing part-way), the row comes back and
    # must still point at an existing file.
    transaction.on_commit(partial(delete_storage_file, 'kyc-documents', instance.document_url))
