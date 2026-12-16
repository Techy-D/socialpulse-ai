# SocialPulse AI — Project Structure and Architecture

## 1. Overview

SocialPulse AI is an AI-powered social media intelligence and automation platform.

The project is organized into separate application components to keep frontend development, backend services, shared API specifications, and supporting scripts independent and maintainable.

The backend provides the API and application logic, while the frontend provides the user-facing interface.

## 2. Repository Structure

The repository is organized into the following main directories:

```text
socialpulse-ai/
│
├── .github/
│   └── workflows/
│       └── ci.yml
│
├── backend/
│   ├── app/
│   │   ├── api/
│   │   │   └── v1/
│   │   ├── core/
│   │   ├── db/
│   │   ├── adapters/
│   │   └── nlp/
│   │
│   ├── tests/
│   ├── requirements.txt
│   └── requirements-dev.txt
│
├── frontend/
│
├── shared/
│   └── openapi.json
│
├── scripts/
│
├── docs/
│
├── fixtures/
│
├── pytest.ini
├── guide.txt
└── README.md
```

## 3. Directory Responsibilities

### 3.1 Backend

The backend is implemented using Python and FastAPI.

It contains the application's API endpoints, business logic, configuration, database access, integrations, and automated tests.

Important directories:

- `app/api/v1/` — Versioned API endpoints and router registration.
- `app/core/` — Application configuration and shared core functionality, including authentication.
- `app/db/` — Supabase client and database utility modules.
- `app/adapters/` — Platform and data-source adapter implementations.
- `app/nlp/` — Natural language processing and AI-related functionality.
- `tests/` — Backend automated tests.

The application entry point is:

`backend/app/main.py`

It creates the FastAPI application, configures CORS, and registers the versioned API router under `/api/v1`.

### 3.2 Frontend

The `frontend/` directory contains the user-facing application.

It is maintained separately from the backend so that the interface and backend services can evolve independently.

### 3.3 Shared

The `shared/` directory contains artifacts shared between application components.

The OpenAPI specification is generated from the FastAPI application and stored as:

`shared/openapi.json`

This provides a machine-readable API contract for frontend and backend integration.

### 3.4 Scripts

The `scripts/` directory contains supporting development and operational scripts.

These include scripts for exporting the OpenAPI specification, generating demo data, seeding the database, and verifying database records.

### 3.5 Documentation

The `docs/` directory contains project documentation, database information, and API contracts.

Documentation is maintained separately from implementation code to make technical decisions and system behavior easier to understand.

### 3.6 Fixtures

The `fixtures/` directory stores sample and expected data used by automated tests and development workflows.

## 4. Backend Application Architecture

The backend follows a modular structure.

The main request flow is:

```text
Frontend
   |
   v
FastAPI Application
   |
   v
API Router (/api/v1)
   |
   v
Versioned API Endpoints
   |
   v
Core Services / Application Logic
   |
   v
Adapters and Database Utilities
   |
   v
Supabase / External Services
```

The API router is defined in:

`backend/app/api/v1/router.py`

It registers the available endpoint routers, including authentication-related, analytics, dashboard, publishing, synchronization, and audience functionality.

The application entry point is:

`backend/app/main.py`

## 5. API Versioning

The backend exposes its API under the `/api/v1` prefix.

This provides a version boundary for API development and helps maintain compatibility as the application evolves.

The health endpoint is available at:

`GET /api/v1/health`

The protected endpoint demonstrates authenticated API access:

`GET /api/v1/protected`

## 6. Configuration and Environment

Backend configuration is centralized in:

`backend/app/core/config.py`

The application uses environment-based settings for configuration such as:

- Supabase connection details.
- Authentication credentials.
- External API credentials.
- AI provider configuration.
- Application environment and CORS settings.

Sensitive credentials must be kept in local environment configuration and must never be committed to the repository.

## 7. Testing and Code Quality

The project uses:

- **Pytest** for automated backend testing.
- **Ruff** for linting and formatting.
- **Pre-commit** for automated checks before commits.
- **GitHub Actions** for backend CI validation.

The root `pytest.ini` configures the backend test directory and Python import path.

The GitHub Actions workflow at `.github/workflows/ci.yml` runs backend dependency installation, Ruff checks, and Pytest for pull requests and pushes to `main`.

## 8. OpenAPI Workflow

The OpenAPI specification is generated from the FastAPI application.

Run the export script from the repository root:

```cmd
python scripts/export_openapi.py
```

The generated specification is written to:

`shared/openapi.json`

This helps keep the API contract aligned with the actual backend endpoints.

## 9. Development Setup

The repository includes `guide.txt`, which documents the Windows development environment, virtual environment activation, VS Code configuration, testing, linting, Git workflow, and troubleshooting.

For the complete development setup instructions, refer to:

`guide.txt`

## 10. Design Principles

The initial project structure follows these principles:

1. Separation of frontend and backend responsibilities.
2. Modular backend organization.
3. Versioned API endpoints.
4. Centralized application configuration.
5. Shared API specifications.
6. Automated testing and code-quality checks.
7. Environment-based management of sensitive credentials.
8. Documentation maintained alongside implementation.

## 11. Summary

The initial project foundation establishes a modular repository structure for SocialPulse AI.

It provides separate frontend and backend components, a versioned FastAPI application, shared API specifications, supporting scripts, documentation, and automated quality checks.

This structure provides the foundation for implementing additional platform integrations, analytics, AI capabilities, and automation features.
