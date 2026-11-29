import os

from app import create_app

if (os.environ.get("FLASK_ENV") == "production" or os.environ.get("APP_ENV") == "production") and not os.environ.get("SECRET_KEY"):
    raise RuntimeError("SECRET_KEY must be set outside development.")

app = create_app()
if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
