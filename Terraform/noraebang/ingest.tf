# Ingest Lambda: reads ID3 tags from new MP3s and indexes them in DynamoDB.
# The package (ingest.py + mutagen) is assembled into build/ingest by the deploy workflow
# before Terraform runs; see "Build Lambda Packages" in noraebangDeploy.yml.

data "archive_file" "ingest" {
  type        = "zip"
  source_dir  = "${path.module}/build/ingest"
  output_path = "${path.module}/build/ingest.zip"
}

resource "aws_iam_role" "ingest" {
  name               = "noraebang-ingest"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "ingest_logs" {
  role       = aws_iam_role.ingest.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "ingest" {
  statement {
    sid       = "ReadMusic"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*/music/*"]
  }
  statement {
    sid       = "WriteAlbumArt"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.library.arn}/users/*/art/*"]
  }
  statement {
    sid       = "IndexTracks"
    actions   = ["dynamodb:UpdateItem", "dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.main.arn]
  }
}

resource "aws_iam_role_policy" "ingest" {
  role   = aws_iam_role.ingest.id
  policy = data.aws_iam_policy_document.ingest.json
}

resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/noraebang-ingest"
  retention_in_days = 14
}

resource "aws_lambda_function" "ingest" {
  function_name    = "noraebang-ingest"
  handler          = "ingest.lambda_handler"
  runtime          = "python3.12"
  role             = aws_iam_role.ingest.arn
  filename         = data.archive_file.ingest.output_path
  source_code_hash = data.archive_file.ingest.output_base64sha256
  memory_size      = 512
  timeout          = 60

  # Big enough for long mixes downloaded to /tmp.
  ephemeral_storage {
    size = 1024
  }

  environment {
    variables = {
      TABLE_NAME = aws_dynamodb_table.main.name
    }
  }

  depends_on = [aws_cloudwatch_log_group.ingest]
}

resource "aws_lambda_permission" "s3_ingest" {
  statement_id   = "AllowS3Invoke"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.ingest.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.library.arn
  source_account = data.aws_caller_identity.current.account_id
}

data "aws_caller_identity" "current" {}
