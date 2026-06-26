variable "project" {
  description = "Name prefix applied to every resource."
  type        = string
  default     = "relay"
}

variable "region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-west-2"
}

variable "image_tag" {
  description = "Container image tag deployed for both the api and worker services."
  type        = string
  default     = "latest"
}

variable "llm_mode" {
  description = "mock (free, default) or live. live makes real, billable LLM calls (Claude, OpenAI, Gemini, …)."
  type        = string
  default     = "mock"

  validation {
    condition     = contains(["mock", "live"], var.llm_mode)
    error_message = "llm_mode must be \"mock\" or \"live\"."
  }
}

variable "anthropic_api_key" {
  description = "LLM provider API key (Claude, OpenAI, Gemini, …). Required when llm_mode = live. Stored in SSM. Live mode currently reads ANTHROPIC_API_KEY."
  type        = string
  default     = ""
  sensitive   = true
}

variable "api_desired_count" {
  description = "Number of api (control-plane) tasks."
  type        = number
  default     = 1
}

variable "worker_desired_count" {
  description = "Number of worker tasks. This is the async throughput knob."
  type        = number
  default     = 2
}

variable "task_cpu" {
  description = "Fargate task CPU units (256 = 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "task_memory" {
  description = "Fargate task memory (MiB)."
  type        = number
  default     = 512
}

variable "db_instance_class" {
  description = "RDS instance class. db.t4g.micro is the cheapest burstable option."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_allocated_storage" {
  description = "RDS storage (GiB)."
  type        = number
  default     = 20
}

variable "visibility_timeout_seconds" {
  description = "SQS visibility timeout. Must exceed the worst-case single-step time so a slow step is not redelivered while still running."
  type        = number
  default     = 60
}

variable "max_receive_count" {
  description = "Deliveries attempted before a step message is parked in the DLQ."
  type        = number
  default     = 5
}
