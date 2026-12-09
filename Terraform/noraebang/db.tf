# Single table, partitioned per listener:
#   PK = USER#<slug>   SK = TRACK#<id>      track metadata (written by the ingest Lambda)
#   PK = USER#<slug>   SK = PLAYLIST#<id>   playlists (written by the API)
#   GSI1: GSI1PK = USER#<slug>#GENRE#<genre>, GSI1SK = albumartist#album#disc#track#title
resource "aws_dynamodb_table" "main" {
  name         = "noraebang"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }
  attribute {
    name = "GSI1PK"
    type = "S"
  }
  attribute {
    name = "GSI1SK"
    type = "S"
  }

  global_secondary_index {
    name            = "GSI1"
    hash_key        = "GSI1PK"
    range_key       = "GSI1SK"
    projection_type = "ALL"
  }

  # Playlists are hand-made, so keep 35 days of restore points.
  point_in_time_recovery {
    enabled = true
  }

  deletion_protection_enabled = true
}
