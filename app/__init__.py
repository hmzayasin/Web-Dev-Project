from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from pathlib import Path
from config import Config
db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"
def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if test_config: app.config.update(test_config)
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    Path(app.instance_path).mkdir(exist_ok=True)
    db.init_app(app); login_manager.init_app(app)
    from app.models import User, Employer, Vacancy
    from app.csrf import init_csrf
    from app.vacancies import vacancies_bp
    init_csrf(app)
    from app.auth import auth_bp
    from app.main import main_bp
    from app.moderation import moderation_bp
    from app.saved import saved_bp, init_saved
    from app.apply_window import init_apply_window
    from app.team import team_bp
    from app.account import account_bp
    from app.retention import init_retention, purge_expired_cvs
    from app.upload_reconcile import init_reconcile, reconcile_on_startup
    from app.mailer import mail_bp, init_mail
    from app.notifications import init_notifications
    from app.interviews import interviews_bp, init_interviews, seed_interview_slots
    from app.messages import messages_bp, init_messages
    from app.assignments import assignments_bp
    from app import timeutil
    app.register_blueprint(main_bp); app.register_blueprint(auth_bp); app.register_blueprint(vacancies_bp)
    app.register_blueprint(moderation_bp)
    app.register_blueprint(saved_bp); init_saved(app)
    init_apply_window(app)
    app.register_blueprint(team_bp); app.register_blueprint(account_bp); init_retention(app); init_reconcile(app)
    for blueprint in (mail_bp, interviews_bp, messages_bp, assignments_bp):
        app.register_blueprint(blueprint)
    init_mail(app); init_notifications(); init_interviews(); init_messages(app)
    if not timeutil.configure(app.config.get("APP_TIMEZONE", timeutil.DEFAULT_TIMEZONE)):
        app.logger.warning("Unknown APP_TIMEZONE %r (on Windows run: pip install tzdata). Using UTC.",
                           app.config.get("APP_TIMEZONE"))
    app.jinja_env.filters["local"] = timeutil.format_local
    app.jinja_env.globals["app_timezone"] = timeutil.tz_name
    with app.app_context():
        db.create_all()
        from app.schema_migrations import upgrade_schema
        upgrade_schema(db.engine)
        if not User.query.first():
            employer = Employer(name="Northstar Technologies", description="A growing technology team.", status="verified")
            db.session.add(employer); db.session.flush()
            demo = [
                User(name="Demo Applicant", email="applicant@inrole.demo", role="applicant"),
                User(name="Demo Recruiter", email="recruiter@inrole.demo", role="recruiter", employer_id=employer.id),
                User(name="Demo Reviewer", email="reviewer@inrole.demo", role="reviewer", employer_id=employer.id),
                User(name="Demo Administrator", email="admin@inrole.demo", role="admin")]
            for u in demo: u.set_password("InRole123!"); db.session.add(u)
            db.session.flush()
            db.session.add_all([
                Vacancy(employer_id=employer.id,title="Graduate Software Developer",location="Dublin / Hybrid",job_type="Graduate",description="Build reliable web applications with a collaborative engineering team.",status="open"),
                Vacancy(employer_id=employer.id,title="Junior Data Analyst",location="Dublin",job_type="Full-time",description="Turn data into useful insights and support better decisions.",status="open"),
                Vacancy(employer_id=employer.id,title="Frontend Developer Intern",location="Remote",job_type="Internship",description="Help create accessible and engaging user experiences.",status="open")])
            db.session.commit()
        from app.seed_vacancies import seed_showcase_vacancies, seed_vacancies
        seed_vacancies()
        seed_showcase_vacancies()
        purge_expired_cvs()          # CV retention rule (app/retention.py)
        reconcile_on_startup(app)    # remove old orphaned CV files (app/upload_reconcile.py)
        seed_interview_slots()       # demo interview times (app/interviews.py)
    return app
