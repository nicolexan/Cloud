# Private bucket that remembers which (hashed) IPs have visited in the last 24 hours.
# Objects live at visitors/<hmac-sha256 of IP>. The Lambda decides "seen recently" from
# LastModified, so the lifecycle rule below is only cleanup and its timing doesn't matter.
resource "aws_s3_bucket" "visitors" {
  bucket = "${var.bucket_name}-visitors"
  tags = {
    Project = var.domain_name
  }
}

resource "aws_s3_bucket_public_access_block" "visitors" {
  bucket = aws_s3_bucket.visitors.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "visitors" {
  bucket = aws_s3_bucket.visitors.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "visitors" {
  bucket = aws_s3_bucket.visitors.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "visitors" {
  bucket = aws_s3_bucket.visitors.id

  rule {
    id     = "expire-visitor-markers"
    status = "Enabled"

    filter {
      prefix = "visitors/"
    }

    # Lifecycle works in whole days and runs asynchronously; markers are removed within ~1-2 days.
    expiration {
      days = 1
    }
  }
}

# Secret salt for hashing IPs so raw addresses are never stored.
resource "random_password" "ip_hash_salt" {
  length  = 48
  special = false
}
