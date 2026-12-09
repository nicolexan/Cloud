# Shares the portfolio's state bucket and lock table, under its own key so the states never collide.
terraform {
  backend "s3" {
    bucket         = "nicolexanportfolio-tfstate"
    key            = "noraebang/terraform.tfstate"
    region         = "us-east-1"
    dynamodb_table = "terraform-locks"
    encrypt        = true
  }
}
