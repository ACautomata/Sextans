import os

from postgres_harness import holder

os.environ.setdefault("INTERNAL_JWT_SECRET", "skeleton-import-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

planning_cluster = holder.planning_cluster
