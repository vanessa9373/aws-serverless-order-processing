# Cognito customer identity for the HTTP API JWT authorizer.
#
# API Gateway validates signature, issuer, audience, and route scopes before
# invoking a Lambda. Handlers derive customer ownership exclusively from the
# verified JWT `sub` claim; request bodies, arbitrary headers, and unverified
# tokens are never trusted (see docs/decisions/005-api-authentication-and-authorization.md).

resource "aws_cognito_user_pool" "customers" {
  name = "${var.project_name}-${var.environment}-customers"

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  # Customer accounts are provisioned by trusted administrators; public
  # self-signup is disabled for this API-only user pool.
  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  mfa_configuration = "ON"

  software_token_mfa_configuration {
    enabled = true
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_numbers                  = true
    require_symbols                  = true
    require_uppercase                = true
    temporary_password_validity_days = 7
  }

  deletion_protection = "ACTIVE"

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_cognito_resource_server" "orders_api" {
  identifier   = var.cognito_resource_server_identifier
  name         = "${var.project_name}-${var.environment}-orders-api"
  user_pool_id = aws_cognito_user_pool.customers.id

  scope {
    scope_name        = "orders:write"
    scope_description = "Submit flash-sale orders"
  }

  scope {
    scope_name        = "orders:read"
    scope_description = "Read the caller's own order status"
  }

  scope {
    scope_name        = "inventory:read"
    scope_description = "Read sale inventory"
  }
}

locals {
  # Cognito access tokens carry custom resource-server scopes as
  # "<resource_server_identifier>/<scope_name>"; HTTP API route
  # authorization_scopes must match that exact token scope value.
  orders_write_scope   = "${aws_cognito_resource_server.orders_api.identifier}/orders:write"
  orders_read_scope    = "${aws_cognito_resource_server.orders_api.identifier}/orders:read"
  inventory_read_scope = "${aws_cognito_resource_server.orders_api.identifier}/inventory:read"
}

resource "aws_cognito_user_pool_client" "customers_app" {
  name         = "${var.project_name}-${var.environment}-customers-app"
  user_pool_id = aws_cognito_user_pool.customers.id

  # Public client (SPA/mobile): no client secret is embedded or stored.
  generate_secret = false

  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]

  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes = [
    "openid",
    "email",
    local.orders_write_scope,
    local.orders_read_scope,
    local.inventory_read_scope,
  ]
  callback_urls                = [var.cognito_callback_url]
  supported_identity_providers = ["COGNITO"]

  prevent_user_existence_errors = "ENABLED"
  enable_token_revocation       = true

  access_token_validity  = 1
  id_token_validity      = 1
  refresh_token_validity = 7
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  refresh_token_rotation {
    feature                    = "ENABLED"
    retry_grace_period_seconds = 30
  }

  depends_on = [aws_cognito_resource_server.orders_api]
}

resource "aws_apigatewayv2_authorizer" "cognito_jwt" {
  api_id           = aws_apigatewayv2_api.orders_api.id
  name             = "${var.project_name}-${var.environment}-cognito-jwt"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer   = "https://cognito-idp.${var.aws_region}.amazonaws.com/${aws_cognito_user_pool.customers.id}"
    audience = [aws_cognito_user_pool_client.customers_app.id]
  }
}
