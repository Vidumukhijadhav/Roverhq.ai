variable "region" {
  type    = string
  default = "us-east-1"
}

variable "webhook_secret" {
  type        = string
  default     = null
  sensitive   = true
  description = "HMAC secret shared with the system that submits jobs (min 32 chars). Null = generate one and keep it in Secrets Manager."
  validation {
    condition     = var.webhook_secret == null || try(length(var.webhook_secret) >= 32, false)
    error_message = "webhook_secret must be at least 32 characters."
  }
}

variable "protected_branches" {
  type        = string
  default     = "main"
  description = "Comma-separated branch names whose (non-fork) builds are trusted"
}

variable "use_spot" {
  type        = bool
  default     = true
  description = "Use Spot for hosts above the On-Demand base. false makes every host On-Demand."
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

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/16"
}

variable "monthly_budget_usd" {
  type        = number
  default     = 200
  description = "Account-level monthly cost alert threshold (only created when alarm_email is set)."
}

# ---------------- EC2 Spot fleet ----------------
variable "min_hosts" {
  type        = number
  default     = 1
  description = "Hosts kept running when idle (they provide the warm slots)."
}

variable "max_hosts" {
  type        = number
  default     = 2
  description = "Upper bound on hosts. Also bounded by your account's Spot vCPU quota. Raise both together."
}

variable "on_demand_base_hosts" {
  type        = number
  default     = 1
  description = "Hosts that are always On-Demand (never reclaimed). Everything above is Spot."
}

variable "host_instance_types" {
  type        = list(string)
  default     = []
  description = "Exact host instance types (e.g. [\"t3.micro\"] for a cheap test fleet). Empty = attribute-based selection across many types (production)."
}

variable "host_vcpu_min" {
  type    = number
  default = 4
}

variable "host_vcpu_max" {
  type    = number
  default = 16
}

variable "host_memory_mib_min" {
  type        = number
  default     = 8192
  description = "Minimum host memory (MiB). The AWS API requires a memory floor in addition to the per-vCPU ratio."
}

variable "host_disk_gb" {
  type    = number
  default = 100
}

variable "job_runtime" {
  type        = string
  default     = "runsc"
  description = "Container runtime for job sandboxes: runsc (gVisor, default) or runc (no extra isolation; do not use for untrusted code)."
  validation {
    condition     = contains(["runsc", "runc"], var.job_runtime)
    error_message = "job_runtime must be runsc or runc."
  }
}

variable "gvisor_release" {
  type        = string
  default     = "20261130.0"
  description = "Pinned gVisor release (a dated folder under storage.googleapis.com/gvisor/releases/release/). gVisor no longer publishes a 'latest' alias."
}

variable "job_cpus" {
  type    = number
  default = 1
}

variable "job_memory_mb" {
  type    = number
  default = 1024
}

variable "cpu_overcommit" {
  type        = number
  default     = 2
  description = "Concurrent jobs per vCPU slot. CI jobs are mostly waiting on IO, so 2 is typical."
}

variable "assumed_slots_per_host" {
  type        = number
  default     = 8
  description = "Slots per host the scaler assumes when sizing the fleet (agents compute their real count from CPU and memory)."
}

variable "headroom_percent" {
  type        = number
  default     = 25
  description = "Extra capacity kept beyond current demand. This is the cost vs start-latency dial."
}

variable "warm_slots" {
  type        = number
  default     = 4
  description = "Free slots always kept available, so a first job never waits for a host to boot."
}

variable "runner_image_tag" {
  type        = string
  default     = "unset"
  description = "Immutable runner image tag. deploy.sh derives it from the contents of runner/."
}
