from celery import Celery
from kombu import Exchange, Queue

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "drone_acharya",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.workers.tasks.cog_task",
        "app.workers.tasks.topology_task",
        "app.workers.tasks.ai_inference_task",
        "app.workers.tasks.publication_task",
        "app.workers.tasks.reference_import_task",
        "app.workers.tasks.reconciliation_task",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_default_queue="cpu_geo",
    task_queues=(
        Queue("cpu_geo", Exchange("cpu_geo"), routing_key="cpu_geo"),
        Queue("ml_onnx", Exchange("ml_onnx"), routing_key="ml_onnx"),
    ),
    task_routes={
        "app.workers.tasks.cog_task.convert_to_cog_task": {"queue": "cpu_geo"},
        "app.workers.tasks.topology_task.run_topology_qa": {"queue": "cpu_geo"},
        "app.workers.tasks.publication_task.publish_part_pmtiles_task": {"queue": "cpu_geo"},
        "app.workers.tasks.reference_import_task.import_reference_dataset_task": {"queue": "cpu_geo"},
        "app.workers.tasks.reconciliation_task.run_reconciliation_task": {"queue": "cpu_geo"},
        "app.workers.tasks.ai_inference_task.run_ai_extraction": {"queue": "ml_onnx"},
    },
    broker_connection_retry_on_startup=True,
    result_expires=86400,
)
