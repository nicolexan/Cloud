variable "domain_name" {
  type = string
  default = "nicolexan.com"
}
variable "bucket_name" {
  type = string
  default = "nicolexanportfolio"
}
variable "region" {
    type = string
    default = "us-east-1"
}
variable "api_throttle_rate_limit" {
  description = "Steady-state requests per second allowed on the visitor count API (all callers combined)"
  type        = number
  default     = 5
}

variable "api_throttle_burst_limit" {
  description = "Burst capacity for the visitor count API (all callers combined)"
  type        = number
  default     = 10
}

variable "visitor_window_hours" {
  description = "How long an IP is remembered before a repeat visit counts again"
  type        = number
  default     = 24
}
