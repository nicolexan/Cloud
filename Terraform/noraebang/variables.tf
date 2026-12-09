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
