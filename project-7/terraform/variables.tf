variable "region" {
  type    = string
  default = "us-east-1"
}

variable "webhook_secret" {
  type        = string
  sensitive   = true
  description = "HMAC secret shared with the system that submits jobs (min 32 chars)"
  validation {
    condition     = length(var.webhook_secret) >= 32
    error_message = "webhook_secret must be at least 32 characters."
  }
}

variable "protected_branches" {
  type        = string
  default     = "main"
  description = "Comma-separated branch names whose (non-fork) builds are trusted"
}

variable "max_parallel_jobs" {
  type        = number
  default     = 8
  description = "Maximum concurrent 2-vCPU Fargate tasks (8 tasks = 16 Fargate vCPUs)."
  validation {
    condition     = var.max_parallel_jobs >= 1 && var.max_parallel_jobs <= 8
    error_message = "max_parallel_jobs must be between 1 and 8 to cap Fargate at 16 vCPUs."
  }
}

variable "max_job_timeout" {
  type    = number
  default = 3600
  validation {
    condition     = var.max_job_timeout >= 1 && var.max_job_timeout <= 3600
    error_message = "max_job_timeout must be between 1 and 3600 seconds."
  }
}

variable "api_rate_limit" {
  type        = number
  default     = 500
  description = "Steady-state API requests per second"
}

variable "api_burst_limit" {
  type    = number
  default = 2000
}

variable "alarm_email" {
  type        = string
  default     = ""
  description = "Email address subscribed to alarms (empty = no subscription)"
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "force_destroy_bucket" {
  type        = bool
  default     = false
  description = "Allow terraform destroy to delete a non-empty cache/results bucket"
}
