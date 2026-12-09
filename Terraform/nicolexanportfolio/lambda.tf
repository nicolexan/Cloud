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

# Secret salt for hashing IPs so raw addresses are never stored.
resource "random_password" "ip_hash_salt" {
  length  = 48
  special = false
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
      VISITOR_WINDOW_HOURS = tostring(var.visitor_window_hours)
      IP_HASH_SALT         = random_password.ip_hash_salt.result
    }
  }
}
