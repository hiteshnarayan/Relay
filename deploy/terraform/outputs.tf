output "ecr_repository_url" {
  description = "Push the Relay image here (tag = var.image_tag) before applying services."
  value       = aws_ecr_repository.app.repository_url
}

output "step_queue_url" {
  description = "SQS step queue URL (SQS_QUEUE_URL for the app)."
  value       = aws_sqs_queue.steps.id
}

output "dlq_url" {
  description = "Dead-letter queue URL. Messages parked after max_receive_count failures."
  value       = aws_sqs_queue.steps_dlq.id
}

output "db_endpoint" {
  description = "RDS Postgres endpoint (host). Not publicly reachable."
  value       = aws_db_instance.main.address
}

output "cluster_name" {
  description = "ECS cluster name."
  value       = aws_ecs_cluster.main.name
}

output "api_service" {
  description = "ECS api service name. Find its public IP via the running task's ENI."
  value       = aws_ecs_service.api.name
}

output "worker_service" {
  description = "ECS worker service name. Scale desired_count to add async throughput."
  value       = aws_ecs_service.worker.name
}
