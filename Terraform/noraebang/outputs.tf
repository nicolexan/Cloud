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

# These feed the web app's build env (PUBLIC_COGNITO_*). None of them are secret.
output "cognito_user_pool_id" {
  value = aws_cognito_user_pool.main.id
}

output "cognito_client_id" {
  value = aws_cognito_user_pool_client.app.id
}

output "cognito_auth_domain" {
  value = "https://${local.auth_domain}"
}

output "test_login_url" {
  description = "Open in a browser to test Google login before the app exists"
  value       = "https://${local.auth_domain}/oauth2/authorize?identity_provider=Google&response_type=code&scope=openid+email+profile&client_id=${aws_cognito_user_pool_client.app.id}&redirect_uri=https://${local.app_domain}/login/callback"
}

output "library_bucket" {
  value = aws_s3_bucket.library.bucket
}

output "dynamodb_table" {
  value = aws_dynamodb_table.main.name
}

output "upload_example" {
  description = "Bulk-upload a folder of MP3s into a listener's library"
  value       = "aws s3 sync ./my-mp3s s3://${aws_s3_bucket.library.bucket}/users/<slug>/music/ --exclude \"*\" --include \"*.mp3\""
}

output "api_url" {
  value = "https://${local.api_domain}"
}
