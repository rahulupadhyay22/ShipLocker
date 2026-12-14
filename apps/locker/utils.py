"""File upload utilities for Supabase Storage (Private Buckets).

All 3 buckets are PRIVATE for security:
- parcel-images: Inspection photos
- invoices: Purchase invoices  
- kyc-documents: Identity documents

Files are accessed via SIGNED URLs that expire after 1 hour.
"""

import uuid
import os
import logging
from django.core.files.uploadedfile import UploadedFile
from django.core.cache import cache
from apps.accounts.services import SupabaseStorage

logger = logging.getLogger('security')


def get_user_locker_id(user) -> str:
    """Get user's locker_id for folder organization.
    
    Falls back to user UUID if no locker exists.
    """
    try:
        if hasattr(user, 'locker') and user.locker:
            return user.locker.locker_id
    except Exception:
        pass
    # Fallback to user ID (UUID)
    return str(user.id)


# =============================================================================
# UPLOAD FUNCTIONS - Return file path (not URL since buckets are private)
# =============================================================================

def upload_invoice(file: UploadedFile, locker_id: str, parcel_display_id: str, is_personal_shop: bool = False) -> str:
    """Upload invoice to private Supabase Storage.

    Storage structure: {my-trunk|personal-shopper}/{locker_id}/{parcel_display_id}/invoice.ext
    Fixed filename (no random suffix): re-uploading a new invoice for the same
    parcel overwrites the old one at the same path, since Parcel.invoice_url
    only ever points at one file — a random suffix would just leave the
    previous upload as an orphan nothing references anymore.

    Args:
        file: The uploaded file
        locker_id: User's locker ID (e.g., 'RB-12345')
        parcel_display_id: Parcel display ID (e.g., 'RB-12345-P001')
        is_personal_shop: True if this parcel originated from a TrunkAssist
            (PersonalShopRequest) purchase — routes into personal-shopper/
            instead of my-trunk/.

    Returns:
        File path in storage (use get_signed_invoice_url to access)
    """
    storage = SupabaseStorage()
    ext = os.path.splitext(file.name)[1].lower()
    folder = 'personal-shopper' if is_personal_shop else 'my-trunk'
    filename = f"{folder}/{locker_id}/{parcel_display_id}/invoice{ext}"

    storage.upload_file(
        bucket_name='invoices',
        file_path=filename,
        file_data=file.read(),
        content_type=file.content_type,
        upsert=True
    )
    return filename  # Return path, not URL


def upload_parcel_image(file: UploadedFile, locker_id: str, parcel_display_id: str, is_primary: bool = False) -> str:
    """Upload parcel inspection image to private storage.
    
    Compresses image to max 1920x1080 and 80% quality to reduce size.
    
    Args:
        file: The uploaded file
        locker_id: User's locker ID (e.g., 'RB-12345')
        parcel_display_id: Parcel display ID (e.g., 'RB-12345-P001')
        is_primary: Whether this is the primary image
    
    Storage structure: my-trunk/{locker_id}/{parcel_display_id}/{image_name}.ext
    Example: my-trunk/RB-12345/RB-12345-P001/primary_abc123.jpg

    Returns:
        File path in storage (use get_signed_parcel_image_url to access)
    """
    storage = SupabaseStorage()
    ext = os.path.splitext(file.name)[1].lower()
    prefix = "primary" if is_primary else "photo"
    # Organized by: my-trunk/locker_id/parcel_display_id/image_name.ext
    filename = f"my-trunk/{locker_id}/{parcel_display_id}/{prefix}_{uuid.uuid4().hex[:6]}{ext}"
    
    # Compress image if it's an image file
    file_data = file.read()
    content_type = file.content_type
    
    if ext in ['.jpg', '.jpeg', '.png', '.webp']:
        try:
            from PIL import Image, ImageOps
            import io
            
            img = Image.open(io.BytesIO(file_data))
            
            # Convert to RGB (in case of RGBA/P)
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            
            # Auto-orient based on EXIF tag
            img = ImageOps.exif_transpose(img)
            
            # Resize if too large (max 1920x1920)
            img.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
            
            # Save to buffer with compression
            output = io.BytesIO()
            img.save(output, format='JPEG', quality=80, optimize=True)
            file_data = output.getvalue()
            content_type = 'image/jpeg'
            filename = os.path.splitext(filename)[0] + '.jpg'  # Force jpg extension
        except Exception:
            logger.exception("Image compression failed, uploading original")
    
    storage.upload_file(
        bucket_name='parcel-images',
        file_path=filename,
        file_data=file_data,
        content_type=content_type
    )
    return filename  # Return path, not URL


def upload_kyc_document(file: UploadedFile, locker_id: str, doc_type: str) -> str:
    """Upload KYC document to private storage.
    
    Args:
        file: The uploaded file
        locker_id: User's locker ID (e.g., 'RB-12345') for folder organization
        doc_type: Type of KYC document (aadhaar, passport, etc.)
    
    Returns:
        File path in storage (use get_signed_kyc_url to access)
    """
    storage = SupabaseStorage()
    ext = os.path.splitext(file.name)[1].lower()
    # Simple path: locker_id folder with descriptive filename
    filename = f"{locker_id}/{doc_type}_{uuid.uuid4().hex[:8]}{ext}"
    
    storage.upload_file(
        bucket_name='kyc-documents',
        file_path=filename,
        file_data=file.read(),
        content_type=file.content_type
    )
    return filename


def upload_shipment_document(file: UploadedFile, locker_id: str, shipment_display_id: str, doc_type: str) -> str:
    """Upload shipment document to private storage.
    
    Args:
        file: The uploaded file
        locker_id: User's locker ID (e.g., 'RB-12345')
        shipment_display_id: Shipment display ID (e.g., 'RB-12345-S001')
        doc_type: Type of document (declaration, invoice, etc.)
    
    Example path: shipment/RB-12345/customs_RB-12345-S001_abc123.pdf
    """
    storage = SupabaseStorage()
    ext = os.path.splitext(file.name)[1].lower()
    # Path: shipment/{locker_id}/{doc_type}_{shipment_display_id}_{unique}.ext
    filename = f"shipment/{locker_id}/{doc_type}_{shipment_display_id}_{uuid.uuid4().hex[:6]}{ext}"
    
    storage.upload_file(
        bucket_name='invoices',
        file_path=filename,
        file_data=file.read(),
        content_type=file.content_type
    )
    return filename


def upload_personal_shop_invoice(file: UploadedFile, locker_id: str, request_display_id: str) -> str:
    """Upload a TrunkAssist quotation invoice PDF to private storage.

    Example path: personal-shop/RB-12345/invoice_RB-12345-TA001_abc123.pdf
    """
    storage = SupabaseStorage()
    ext = os.path.splitext(file.name)[1].lower()
    filename = f"personal-shop/{locker_id}/invoice_{request_display_id}_{uuid.uuid4().hex[:6]}{ext}"

    storage.upload_file(
        bucket_name='invoices',
        file_path=filename,
        file_data=file.read(),
        content_type=file.content_type,
    )
    return filename


# =============================================================================
# SIGNED URL FUNCTIONS - Generate temporary URLs for private file access
#
# A signed URL is a bearer link: anyone holding it can open the file with no
# login until it expires, and it can't be revoked. Links leak (screenshots,
# browser history, proxy logs, "copy image address"), so keep them short.
# They are only ever rendered into pages (never emailed/WhatsApp'd), and
# pages mint fresh ones on every load, so short lifetimes are invisible to
# users.
#
# - KYC documents (Aadhaar/passport): 10 minutes, never cached/reused.
# - Parcel images, invoices, shipment docs: 1 hour, reused for at most half
#   that, so a link handed to a page always has >= 30 minutes left.
# =============================================================================

KYC_URL_TTL = 10 * 60
FILE_URL_TTL = 60 * 60
# Bumped from 'signed_url:' when lifetimes were shortened, so links cached
# with the old 7-day/24-hour expiry are never served again.
_CACHE_PREFIX = 'signed_url:v2'


def _signed_url(bucket_name: str, file_path: str, expires_in: int, reuse: bool = True) -> str:
    """Signed URL for a private bucket file, or '' on error. When reused,
    it's reused for at most half its lifetime."""
    if not file_path:
        return ''
    cache_key = f'{_CACHE_PREFIX}:{bucket_name}:{expires_in}:{file_path}'
    if reuse:
        url = cache.get(cache_key)
        if url:
            return url
    try:
        result = SupabaseStorage().get_signed_url(bucket_name, file_path, expires_in)
        url = result.get('signedURL', '') if isinstance(result, dict) else str(result)
        if url and reuse:
            cache.set(cache_key, url, expires_in // 2)
        return url
    except Exception as e:
        logger.warning(f'Signed URL generation failed for {bucket_name}/{file_path}: {e}')
        return ''


def prefetch_signed_urls(bucket_name: str, file_paths, expires_in: int = FILE_URL_TTL):
    """Sign every not-yet-cached path in ONE storage request and cache the
    results, so the per-image _signed_url() calls that follow (while the page
    renders) are cache hits instead of one storage round-trip each."""
    keys = {p: f'{_CACHE_PREFIX}:{bucket_name}:{expires_in}:{p}' for p in set(file_paths) if p}
    if not keys:
        return
    cached = cache.get_many(list(keys.values()))
    missing = [p for p, k in keys.items() if k not in cached]
    if not missing:
        return
    try:
        results = SupabaseStorage().get_signed_urls(bucket_name, missing, expires_in)
    except Exception as e:
        logger.warning(f'Batch signed URL generation failed for {bucket_name}: {e}')
        return  # each image falls back to its own request
    cache.set_many({keys[r['path']]: r['signedURL'] for r in results
                    if r.get('path') in keys and r.get('signedURL') and not r.get('error')},
                   expires_in // 2)


def get_signed_url(bucket_name: str, file_path: str, expires_in: int = FILE_URL_TTL) -> str:
    """Signed URL for any private bucket file (default 1 hour)."""
    return _signed_url(bucket_name, file_path, expires_in)


def get_signed_invoice_url(file_path: str, expires_in: int = FILE_URL_TTL) -> str:
    return _signed_url('invoices', file_path, expires_in)


def get_signed_parcel_image_url(file_path: str, expires_in: int = FILE_URL_TTL) -> str:
    return _signed_url('parcel-images', file_path, expires_in)


def get_signed_kyc_url(file_path: str, expires_in: int = KYC_URL_TTL) -> str:
    """ID documents: short-lived and minted fresh on every call (never
    cached), so no two page views share a link."""
    return _signed_url('kyc-documents', file_path, expires_in, reuse=False)


def get_signed_shipment_doc_url(file_path: str, expires_in: int = FILE_URL_TTL) -> str:
    return _signed_url('invoices', file_path, expires_in)

