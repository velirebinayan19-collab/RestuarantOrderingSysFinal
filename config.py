import os

class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "velire-restaurant-secret-key-2026")
    RESTAURANT_NAME = os.environ.get("RESTAURANT_NAME", "Velire Restaurant")
    THEME_PRIMARY = "#be185d"
    THEME_SECONDARY = "#4b5563"
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    DB_PATH = os.path.join(BASE_DIR, "database", "restaurant.db")
    SCHEMA_PATH = os.path.join(BASE_DIR, "database", "schema.sql")
    BACKUP_DIR = os.path.join(BASE_DIR, "database", "backups")
