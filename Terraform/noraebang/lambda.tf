# ---------- Shared ----------
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---------- PreSignUp: email allowlist ----------
data "archive_file" "presignup" {
  type        = "zip"
  source_file = "${path.module}/lambdas/presignup.py"
  output_path = "${path.module}/build/presignup.zip"
}

resource "aws_iam_role" "presignup" {
  name               = "noraebang-presignup"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

# Only needs to write its own logs.
resource "aws_iam_role_policy_attachment" "presignup_logs" {
  role       = aws_iam_role.presignup.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_cloudwatch_log_group" "presignup" {
  name              = "/aws/lambda/noraebang-presignup"
  retention_in_days = 14
}

resource "aws_lambda_function" "presignup" {
  function_name    = "noraebang-presignup"
  handler          = "presignup.lambda_handler"
  runtime          = "python3.12"
  role             = aws_iam_role.presignup.arn
  filename         = data.archive_file.presignup.output_path
  source_code_hash = data.archive_file.presignup.output_base64sha256
  timeout          = 5

  environment {
    variables = {
      ALLOWED_USERS = jsonencode(local.allowed_users)
    }
  }

  depends_on = [aws_cloudwatch_log_group.presignup]
}

resource "aws_lambda_permission" "cognito_presignup" {
  statement_id  = "AllowCognitoInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.presignup.function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = aws_cognito_user_pool.main.arn
}
