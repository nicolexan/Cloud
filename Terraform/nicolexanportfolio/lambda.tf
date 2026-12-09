resource "aws_iam_role" "lambda_exec_role" {
  name = "nicolexanportfolioLambdaRole"

  assume_role_policy = jsonencode({
    Version = "2012-10-17",
    Statement = [{
      Action = "sts:AssumeRole",
      Effect = "Allow",
      Principal = {
        Service = "lambda.amazonaws.com"
      }
    }]
  })
}

data "archive_file" "lambda" {
  type        = "zip"
  source_file = "view_counter.py"
  output_path = "view_counter.zip"
}

resource "aws_iam_role_policy_attachment" "lambda_dynamodb_access" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonDynamoDBFullAccess"
}

resource "aws_iam_role_policy_attachment" "lambda_logs_access" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "lambda_visitors_access" {
  name = "visitor-markers-s3"
  role = aws_iam_role.lambda_exec_role.id

  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        Effect   = "Allow",
        Action   = ["s3:GetObject", "s3:PutObject"],
        Resource = "${aws_s3_bucket.visitors.arn}/visitors/*"
      },
      {
        # Without ListBucket, HeadObject on a missing key returns 403 instead of 404
        Effect   = "Allow",
        Action   = "s3:ListBucket",
        Resource = aws_s3_bucket.visitors.arn
      }
    ]
  })
}

resource "aws_lambda_function" "view_counter" {
  function_name = "${var.bucket_name}-view-counter"
  handler       = "view_counter.lambda_handler"
  runtime       = "python3.11"
  role          = aws_iam_role.lambda_exec_role.arn
  filename      = data.archive_file.lambda.output_path

  source_code_hash = data.archive_file.lambda.output_base64sha256

  environment {
    variables = {
      TABLE_NAME           = aws_dynamodb_table.db.name
      VISITOR_BUCKET       = aws_s3_bucket.visitors.bucket
      VISITOR_WINDOW_HOURS = tostring(var.visitor_window_hours)
      IP_HASH_SALT         = random_password.ip_hash_salt.result
    }
  }
}
