resource "aws_dynamodb_table" "db" {
  name           = "${var.bucket_name}-views"
  billing_mode   = "PAY_PER_REQUEST"
  hash_key       = "ID"

  attribute {
    name = "ID"
    type = "S"
  }

  # Visitor markers (ID = "visitor#<hash>") carry expires_at and are auto-deleted after it passes.
  # The counter item has no expires_at, so it is never deleted.
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = {
    Project = var.domain_name
  }
}

resource "aws_dynamodb_table_item" "initial_views" {
  table_name = aws_dynamodb_table.db.name
  hash_key   = aws_dynamodb_table.db.hash_key

  item = jsonencode({
    "ID"    = { "S" = "nicolexanportfolio" }
    "views" = { "N" = "2289" }
  })

  lifecycle {
    ignore_changes = [item]
  }
}


