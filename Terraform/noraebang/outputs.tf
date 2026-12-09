output "app_url" {
  value = "https://${local.app_domain}"
}

output "web_bucket" {
  value = aws_s3_bucket.web.bucket
}

output "cloudfront_distribution_id" {
  description = "Save as the DIST_ID secret in the noraebang repo"
  value       = aws_cloudfront_distribution.web.id
}
