variable "region" {
  type    = string
  default = "us-east-1"
}

variable "ami_id" {
  type        = string
  description = "Host AMI produced by deploy/bake_ami.sh"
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

variable "min_units" {
  type        = number
  default     = 0
  description = "Minimum fleet size in vCPU units (keep >0 to absorb spikes without waiting for host boot)"
}

variable "max_units" {
  type        = number
  default     = 19200
  description = "Maximum fleet size in vCPU units (19200 = 100 x 192-vCPU hosts). Raise with Spot quota."
}

variable "units_per_job" {
  type        = number
  default     = 4
  description = "Host vCPU units consumed per 2-vCPU job (SMT off => 4)"
}

variable "headroom" {
  type        = number
  default     = 1.25
  description = "Over-provisioning factor applied to queue demand"
}

variable "max_job_timeout" {
  type    = number
  default = 3600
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
