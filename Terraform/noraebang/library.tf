# Private music library. Layout per listener:
#   users/<slug>/music/...   MP3s (uploaded via aws s3 sync or the web upload page)
#   users/<slug>/art/...     album covers extracted by the ingest Lambda
#   users/<slug>/covers/...  playlist covers uploaded from the app
# Never public: the app streams through short-lived presigned URLs.

variable "library_bucket_name" {
  type    = string
  default = "noraebang-library"
}

resource "aws_s3_bucket" "library" {
  bucket = var.library_bucket_name

  lifecycle {
    prevent_destroy = true # this holds the music
  }
}

resource "aws_s3_bucket_public_access_block" "library" {
  bucket = aws_s3_bucket.library.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "library" {
  bucket = aws_s3_bucket.library.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Versioning = an undo button for accidental deletes/overwrites.
resource "aws_s3_bucket_versioning" "library" {
  bucket = aws_s3_bucket.library.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "library" {
  bucket = aws_s3_bucket.library.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}

    # Deleted/replaced files stay recoverable for 30 days, then stop costing storage.
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # New album covers are staged here only until they're written into the songs.
  rule {
    id     = "expire-staging"
    status = "Enabled"
    filter {
      prefix = "staging/"
    }

    expiration {
      days = 1
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.library]
}

# Browser/Capacitor access for presigned GET (streaming with Range) and PUT (uploads).
resource "aws_s3_bucket_cors_configuration" "library" {
  bucket = aws_s3_bucket.library.id

  cors_rule {
    allowed_methods = ["GET", "HEAD", "PUT"]
    allowed_origins = local.app_origins # defined in api.tf
    allowed_headers = ["*"]
    expose_headers  = ["ETag", "Content-Length", "Content-Range", "Accept-Ranges"]
    max_age_seconds = 3600
  }
}

# Index tracks whenever an MP3 is added or removed. Two suffixes because S3 filters are case-sensitive.
resource "aws_s3_bucket_notification" "library" {
  bucket = aws_s3_bucket.library.id

  dynamic "lambda_function" {
    for_each = [".mp3", ".MP3"]
    content {
      lambda_function_arn = aws_lambda_function.ingest.arn
      events              = ["s3:ObjectCreated:*", "s3:ObjectRemoved:*"]
      filter_prefix       = "users/"
      filter_suffix       = lambda_function.value
    }
  }

  depends_on = [aws_lambda_permission.s3_ingest]
}
