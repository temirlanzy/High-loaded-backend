"""Example Kafka worker for TaskFlow task-events. Processing is idempotent by event id/task id."""
import asyncio
import json
import logging
import os
from aiokafka import AIOKafkaConsumer

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("taskflow-consumer")

async def main():
    consumer = AIOKafkaConsumer(
        "task-events",
        bootstrap_servers=os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
        group_id="taskflow-notifications-v1",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        value_deserializer=lambda value: json.loads(value.decode("utf-8")),
    )
    while True:
        try:
            await consumer.start()
            log.info("Kafka consumer started")
            async for message in consumer:
                event = message.value
                # Demo consumer: replace this log with email/push notification delivery.
                # Commit only after successful handling; production handlers must be idempotent.
                log.info("Processed event: %s", event)
                await consumer.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Consumer failed; retrying in 3 seconds")
            await asyncio.sleep(3)
        finally:
            try:
                await consumer.stop()
            except Exception:
                pass

if __name__ == "__main__":
    asyncio.run(main())
