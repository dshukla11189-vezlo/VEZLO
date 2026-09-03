"""
db.py - Vezlo Demand Forecasting v2

Provides a synchronous PyMongo connection to the same database used by the
FastAPI app (Motor). The forecasting pipeline is CPU-heavy (pandas / LightGBM)
so it's executed in a threadpool with a sync client to keep the async event
loop responsive.
"""
import os
from pymongo import MongoClient


def get_mongo_client() -> MongoClient:
    """Return a PyMongo client using the same MONGO_URL as the FastAPI app."""
    mongo_url = os.environ.get("MONGO_URL")
    if not mongo_url:
        raise RuntimeError("MONGO_URL env var not set")
    return MongoClient(mongo_url)


def get_db():
    """Return the target database (uses DB_NAME env var)."""
    db_name = os.environ.get("DB_NAME")
    if not db_name:
        raise RuntimeError("DB_NAME env var not set")
    client = get_mongo_client()
    return client[db_name]
