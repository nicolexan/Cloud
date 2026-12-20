# HTTP API at https://api.noraebang.nicolexan.com
# Every route requires a valid Cognito ID token (JWT authorizer); the Lambda then maps the
# token's email to a library slug, so each listener only ever touches their own data.

locals {
  api_routes = [
    "GET /me",
    "GET /startup",
    "GET /tracks",
    "GET /tracks/{id}/stream",
    "PATCH /tracks/{id}",
    "GET /playlists",
    "POST /playlists",
    "PUT /playlists/order",
    "GET /playlists/{id}",
    "PATCH /playlists/{id}",
    "DELETE /playlists/{id}",
    "POST /playlists/{id}/cover",
    "POST /uploads",
    "GET /albums/pins",
    "POST /albums/art",
    "PUT /albums/{id}/pin",
    "DELETE /albums/{id}/pin",
    "GET /recent",
    "POST /recent",
    "GET /shuffle",
    "PUT /shuffle",
  ]
  # Browser origins allowed to call the API and fetch library files (also used by library.tf).
  # API Gateway only accepts http(s) origins, which is fine: the Android app (Capacitor)
  # serves from https://localhost. (capacitor://localhost would only be needed for iOS.)
  app_origins = [
    "https://${local.app_domain}",
    "http://localhost:5173",
    "https://localhost",
  ]
}

# ---------- Lambda ----------
# The package (api.py + ingest.py + mutagen, for editing song details) is assembled into
# build/api by the deploy workflow before Terraform runs; see "Build Lambda Packages".
data "archive_file" "api" {
  type        = "zip"
  source_dir  = "${path.module}/build/api"
  output_path = "${path.module}/build/api.zip"
}

resource "aws_iam_role" "api" {
  name               = "noraebang-api"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "api_logs" {
  role       = aws_iam_role.api.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "api" {
  statement {
    sid     = "LibraryData"
    actions = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    resources = [
      aws_dynamodb_table.main.arn,
      "${aws_dynamodb_table.main.arn}/index/*",
    ]
  }
  statement {
    # Presigned URLs act with this role's permissions, so it must be able to read the files.
    sid       = "ReadLibraryFiles"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*"]
  }
  statement {
    # Presigned PUT for playlist covers, and cleanup of replaced/deleted ones.
    sid       = "ManagePlaylistCovers"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*/covers/*"]
  }
  statement {
    # New album covers: presigned PUT into staging/, then read back while rewriting each song.
    sid       = "StageAlbumArt"
    actions   = ["s3:PutObject", "s3:GetObject"]
    resources = ["${aws_s3_bucket.library.arn}/staging/*"]
  }
  statement {
    # Editing a song's details re-indexes it, which saves the cover for a renamed album.
    sid       = "WriteAlbumArt"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*/art/*"]
  }
  statement {
    # Presigned PUT for MP3 uploads from the Upload page, and rewriting tags when editing.
    sid       = "UploadMusic"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*/music/*"]
  }
}

resource "aws_iam_role_policy" "api" {
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/noraebang-api"
  retention_in_days = 14
}

resource "aws_lambda_function" "api" {
  function_name    = "noraebang-api"
  handler          = "api.lambda_handler"
  runtime          = "python3.12"
  role             = aws_iam_role.api.arn
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256

  # Editing a song downloads the MP3, rewrites its tags and uploads it again within one
  # request: more memory also means more network bandwidth, and API Gateway waits up to 30s.
  memory_size = 1024
  timeout     = 29

  # Room for the biggest uploads (300 MB) while their tags are rewritten in /tmp.
  ephemeral_storage {
    size = 1024
  }

  environment {
    variables = {
      TABLE_NAME    = aws_dynamodb_table.main.name
      BUCKET_NAME   = aws_s3_bucket.library.bucket
      ALLOWED_USERS = jsonencode(local.allowed_users)
    }
  }

  depends_on = [aws_cloudwatch_log_group.api]
}

# ---------- API Gateway ----------
resource "aws_apigatewayv2_api" "api" {
  name          = "noraebang-api"
  protocol_type = "HTTP"

  # API Gateway answers CORS preflight itself (no OPTIONS routes needed).
  cors_configuration {
    allow_origins = local.app_origins
    allow_methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    allow_headers = ["authorization", "content-type"]
    max_age       = 3600
  }
}

resource "aws_apigatewayv2_authorizer" "cognito" {
  api_id           = aws_apigatewayv2_api.api.id
  name             = "cognito"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer   = "https://${aws_cognito_user_pool.main.endpoint}"
    audience = [aws_cognito_user_pool_client.app.id]
  }
}

resource "aws_apigatewayv2_integration" "api" {
  api_id                 = aws_apigatewayv2_api.api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "api" {
  for_each = toset(local.api_routes)

  api_id             = aws_apigatewayv2_api.api.id
  route_key          = each.value
  target             = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.api.id
  name        = "$default"
  auto_deploy = true

  # Shared cap across all callers so a runaway client can't run up the bill.
  default_route_settings {
    throttling_rate_limit  = 20
    throttling_burst_limit = 40
  }
}

resource "aws_lambda_permission" "api_invoke" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.api.execution_arn}/*/*"
}

# ---------- Custom domain ----------
resource "aws_apigatewayv2_domain_name" "api" {
  domain_name = local.api_domain

  domain_name_configuration {
    certificate_arn = aws_acm_certificate_validation.cert.certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
}

resource "aws_apigatewayv2_api_mapping" "api" {
  api_id      = aws_apigatewayv2_api.api.id
  domain_name = aws_apigatewayv2_domain_name.api.id
  stage       = aws_apigatewayv2_stage.default.id
}

resource "aws_route53_record" "api" {
  zone_id = data.aws_route53_zone.main.zone_id
  name    = local.api_domain
  type    = "A"

  alias {
    name                   = aws_apigatewayv2_domain_name.api.domain_name_configuration[0].target_domain_name
    zone_id                = aws_apigatewayv2_domain_name.api.domain_name_configuration[0].hosted_zone_id
    evaluate_target_health = false
  }
}
