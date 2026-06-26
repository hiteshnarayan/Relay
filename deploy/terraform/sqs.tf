# The step queue and its dead-letter queue. This is the heart of the durable async
# story: one message == one (run, step). A worker that crashes mid-step never deletes
# the message, so after the visibility timeout SQS redelivers it. executor.py is
# idempotent, so the redelivery resumes instead of re-billing. A message that keeps
# failing past max_receive_count is parked in the DLQ for inspection, not retried forever.

resource "aws_sqs_queue" "steps_dlq" {
  name                      = "${local.name}-steps-dlq"
  message_retention_seconds = 1209600 # 14 days (max), so failures are debuggable later
}

resource "aws_sqs_queue" "steps" {
  name                       = "${local.name}-steps"
  visibility_timeout_seconds = var.visibility_timeout_seconds
  message_retention_seconds  = 345600 # 4 days

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.steps_dlq.arn
    maxReceiveCount     = var.max_receive_count
  })
}

# Let the DLQ redrive messages back to the main queue once a bug is fixed.
resource "aws_sqs_queue_redrive_allow_policy" "dlq" {
  queue_url = aws_sqs_queue.steps_dlq.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.steps.arn]
  })
}
