from celery import Celery

from app.core.config import settings

celery_app = Celery("dolean", broker=settings.redis_url, backend=settings.redis_url, include=["app.tasks.analysis", "app.tasks.correction"])
celery_app.conf.update(task_serializer="json", accept_content=["json"], result_serializer="json", timezone="UTC", enable_utc=True, task_track_started=True)



def peak_memory_mb() -> float:
    """Pico de memoria residente del proceso actual (Linux reporta KiB)."""
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
