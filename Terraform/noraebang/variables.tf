variable "region" {
  type    = string
  default = "us-east-1"
}

variable "root_domain" {
  description = "Existing hosted zone, owned by the nicolexanportfolio Terraform state"
  type        = string
  default     = "nicolexan.com"
}

variable "app_subdomain" {
  type    = string
  default = "noraebang"
}

variable "web_bucket_name" {
  type    = string
  default = "noraebang-web"
}

locals {
  app_domain  = "${var.app_subdomain}.${var.root_domain}" # noraebang.nicolexan.com
  api_domain  = "api.${local.app_domain}"
  auth_domain = "auth.${local.app_domain}"
}

# ---- Secrets: supplied as TF_VAR_* from GitHub secrets, never committed ----

variable "google_client_id" {
  description = "Google OAuth client ID (secret GOOGLE_NORAEBANG_CLIENT_ID)"
  type        = string
  sensitive   = true
}

variable "google_client_secret" {
  description = "Google OAuth client secret (secret GOOGLE_NORAEBANG_CLIENT_SECRET)"
  type        = string
  sensitive   = true
}

variable "allowed_users" {
  description = "Map of allowed Google email to library slug (secret NORAEBANG_ALLOWED_USERS)"
  type        = map(string)
  sensitive   = true

  validation {
    condition     = length(var.allowed_users) > 0
    error_message = "allowed_users must contain at least one email."
  }

  validation {
    condition     = alltrue([for slug in values(var.allowed_users) : can(regex("^[a-z0-9-]+$", slug))])
    error_message = "Slugs may only contain lowercase letters, numbers and dashes."
  }
}

locals {
  # Normalize emails so matching is case-insensitive.
  allowed_users = { for email, slug in var.allowed_users : lower(trimspace(email)) => slug }

  callback_urls = [
    "https://${local.app_domain}/login/callback",
    "http://localhost:5173/login/callback",
    "noraebang://callback",
  ]
  logout_urls = [
    "https://${local.app_domain}/",
    "http://localhost:5173/",
    "noraebang://logout",
  ]
}
