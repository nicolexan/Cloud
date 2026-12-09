# Private bucket for the built web app. Only CloudFront (via OAC) can read it.
resource "aws_s3_bucket" "web" {
  bucket = var.web_bucket_name
}

resource "aws_s3_bucket_public_access_block" "web" {
  bucket = aws_s3_bucket.web.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "web" {
  bucket = aws_s3_bucket.web.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_policy" "web" {
  bucket = aws_s3_bucket.web.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowCloudFrontOAC"
      Effect    = "Allow"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.web.arn}/*"
      Condition = {
        StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.web.arn }
      }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.web]
}

# Placeholder pages so the site works before the SvelteKit app is deployed.
# Created once; the app's deploy workflow overwrites them and Terraform won't revert that.
resource "aws_s3_object" "placeholder" {
  for_each = toset(["index.html", "200.html"])

  bucket       = aws_s3_bucket.web.id
  key          = each.value
  source       = "${path.module}/placeholder/index.html"
  content_type = "text/html; charset=utf-8"

  lifecycle {
    ignore_changes = all
  }
}
