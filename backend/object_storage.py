"""
Object Storage Integration for Emergent Cloud Storage
=====================================================
Handles file uploads/downloads using Emergent's cloud object storage.
Replaces ephemeral pod-local file storage.
"""

import os
import logging
import requests
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# Storage configuration
STORAGE_BASE = (os.environ.get("INTEGRATION_PROXY_URL") or "").strip() or "https://integrations.emergentagent.com"
STORAGE_URL = STORAGE_BASE.rstrip("/") + "/objstore/api/v1/storage"
EMERGENT_KEY = os.environ.get("EMERGENT_LLM_KEY")
APP_NAME = "vezlo-freshflow"  # Prefix all paths to avoid bucket collisions

# Module-level storage key (initialized once, reused globally)
storage_key: Optional[str] = None


def init_storage(force: bool = False) -> str:
    """
    Initialize storage and get a session-scoped storage key.
    Call ONCE at startup. Returns a reusable storage_key.
    
    Args:
        force: If True, discards cached key and mints a new one
        
    Returns:
        storage_key for subsequent operations
        
    Raises:
        Exception if initialization fails
    """
    global storage_key
    
    if storage_key and not force:
        return storage_key
    
    if not EMERGENT_KEY:
        raise ValueError("EMERGENT_LLM_KEY not set in environment")
    
    try:
        resp = requests.post(
            f"{STORAGE_URL}/init",
            json={"emergent_key": EMERGENT_KEY},
            timeout=30
        )
        resp.raise_for_status()
        storage_key = resp.json()["storage_key"]
        logger.info("Object storage initialized successfully")
        return storage_key
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 401:
            logger.error("Storage init failed: Invalid EMERGENT_LLM_KEY or wrong environment")
        elif e.response.status_code == 400:
            logger.error("Storage init failed: Missing emergent_key in request")
        else:
            logger.error(f"Storage init failed: {e}")
        raise
    except Exception as e:
        logger.error(f"Storage init failed: {e}")
        raise


def put_object(path: str, data: bytes, content_type: str) -> dict:
    """
    Upload a file to object storage.
    
    Args:
        path: Storage path (e.g., 'vezlo-freshflow/products/uuid.webp')
        data: File content as bytes
        content_type: MIME type (e.g., 'image/webp')
        
    Returns:
        dict with 'path', 'size', 'etag'
        
    Raises:
        Exception on upload failure
    """
    key = init_storage()
    
    try:
        resp = requests.put(
            f"{STORAGE_URL}/objects/{path}",
            headers={
                "X-Storage-Key": key,
                "Content-Type": content_type
            },
            data=data,
            timeout=120
        )
        
        # Handle 404 (key might be inactive)
        if resp.status_code == 404:
            logger.warning("Storage key inactive, re-initializing...")
            key = init_storage(force=True)
            resp = requests.put(
                f"{STORAGE_URL}/objects/{path}",
                headers={
                    "X-Storage-Key": key,
                    "Content-Type": content_type
                },
                data=data,
                timeout=120
            )
        
        resp.raise_for_status()
        result = resp.json()
        logger.info(f"Uploaded object: {path} ({result.get('size', 0)} bytes)")
        return result
        
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 402:
            logger.error("Storage upload failed: Payment required - check account billing")
        elif e.response.status_code == 403:
            logger.error("Storage upload failed: Key inactive or storage disabled")
        else:
            logger.error(f"Storage upload failed: {e}")
        raise
    except Exception as e:
        logger.error(f"Storage upload failed: {e}")
        raise


def get_object(path: str) -> Tuple[bytes, str]:
    """
    Download a file from object storage.
    
    Args:
        path: Storage path (e.g., 'vezlo-freshflow/products/uuid.webp')
        
    Returns:
        Tuple of (content_bytes, content_type)
        
    Raises:
        Exception on download failure
    """
    key = init_storage()
    
    try:
        resp = requests.get(
            f"{STORAGE_URL}/objects/{path}",
            headers={"X-Storage-Key": key},
            timeout=60
        )
        
        # Handle 404 (key might be inactive OR object doesn't exist)
        if resp.status_code == 404:
            # Try re-initializing storage key first
            logger.warning("Got 404, trying to re-initialize storage key...")
            key = init_storage(force=True)
            resp = requests.get(
                f"{STORAGE_URL}/objects/{path}",
                headers={"X-Storage-Key": key},
                timeout=60
            )
        
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "application/octet-stream")
        return resp.content, content_type
        
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            logger.error(f"Object not found: {path}")
        else:
            logger.error(f"Storage download failed: {e}")
        raise
    except Exception as e:
        logger.error(f"Storage download failed: {e}")
        raise


def get_storage_path(category: str, filename: str) -> str:
    """
    Generate a storage path for a file.
    
    Args:
        category: File category (e.g., 'products', 'invoices')
        filename: Filename (e.g., 'uuid.webp')
        
    Returns:
        Full storage path without leading slash
    """
    return f"{APP_NAME}/{category}/{filename}"


# MIME type mapping
MIME_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "pdf": "application/pdf",
    "json": "application/json",
    "csv": "text/csv",
    "txt": "text/plain"
}


def get_mime_type(filename: str) -> str:
    """Get MIME type from filename extension."""
    ext = filename.split(".")[-1].lower() if "." in filename else "bin"
    return MIME_TYPES.get(ext, "application/octet-stream")
