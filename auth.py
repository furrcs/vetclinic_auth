import hashlib
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime, timedelta
from tkinter import Tk, ttk, messagebox, Toplevel, BOTH, X, LEFT, END

DB_CFG = {
    "host": "localhost", "port": "5432", "dbname": "vetclinic",
    "user": "postgres", "password": "1",
}

MAX_ATTEMPTS = 5
LOCK_MINUTES = 15

def _conn():
    return psycopg2.connect(**DB_CFG, client_encoding="UTF8", cursor_factory=RealDictCursor)

def _exec(sql, params=(), fetch=None):
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            result = cur.fetchone() if fetch == "one" else (cur.fetchall() if fetch == "all" else None)
            conn.commit()
            return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("Пароль минимум 8 символов")
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

def verify_password(password: str, stored: str) -> bool:
    try:
        return hash_password(password) == stored
    except ValueError:
        return False

def log_event(login, event_type, user_id=None, details=None):
    _exec("""INSERT INTO auth_log (user_id, login, event_type, details)
             VALUES (%s,%s,%s,%s)""", (user_id, login, event_type, details))

def get_logs(event_type=None, login=None, limit=300):
    sql = "SELECT log_id, created_at, login, event_type, details FROM auth_log WHERE 1=1"
    params = []
    if event_type:
        sql += " AND event_type = %s"; params.append(event_type)
    if login:
        sql += " AND login ILIKE %s"; params.append(f"%{login}%")
    sql += " ORDER BY created_at DESC LIMIT %s"; params.append(limit)
    return _exec(sql, tuple(params), fetch="all")

class AuthError(Exception): pass

def authenticate(login: str, password: str) -> dict:
    login = (login or "").strip()
    if not login or not password:
        log_event(login, "LOGIN_FAIL", details="Пустые поля")
        raise AuthError("Неверный логин или пароль")

    row = _exec("""
        SELECT u.user_id, u.password_hash, u.is_active, u.failed_attempts, u.locked_until,
            e.role
        FROM users u
        JOIN employees e USING(employee_id)
        WHERE u.login = %s
    """, (login,), fetch="one")

    if not row:
        log_event(login, "LOGIN_FAIL", details="Пользователь не найден")
        raise AuthError("Неверный логин или пароль")

    if not row["is_active"]:
        log_event(login, "LOGIN_FAIL", user_id=row["user_id"], details="Отключён")
        raise AuthError("Учётная запись отключена")

    if row["locked_until"] and row["locked_until"] > datetime.now():
        log_event(login, "LOGIN_FAIL", user_id=row["user_id"], details="Заблокирован")
        raise AuthError(f"Заблокировано до {row['locked_until']:%H:%M}")

    if not verify_password(password, row["password_hash"]):
        failed = row["failed_attempts"] + 1
        if failed >= MAX_ATTEMPTS:
            until = datetime.now() + timedelta(minutes=LOCK_MINUTES)
            _exec("UPDATE users SET failed_attempts=%s, locked_until=%s WHERE user_id=%s",
                  (failed, until, row["user_id"]))
            log_event(login, "LOGIN_LOCKED", user_id=row["user_id"], details=f"{failed} попыток")
            raise AuthError(f"Блокировка на {LOCK_MINUTES} минут")
        _exec("UPDATE users SET failed_attempts=%s WHERE user_id=%s", (failed, row["user_id"]))
        log_event(login, "LOGIN_FAIL", user_id=row["user_id"], details=f"Попытка {failed}")
        raise AuthError("Неверный логин или пароль")

    _exec("UPDATE users SET failed_attempts=0, locked_until=NULL, last_login=NOW() WHERE user_id=%s", (row["user_id"],))
    log_event(login, "LOGIN_SUCCESS", user_id=row["user_id"])
    return {"user_id": row["user_id"], "login": login, "role": row["role"]}

def logout(session):
    log_event(session["login"], "LOGOUT", user_id=session["user_id"])

def change_password(user_id, old, new):
    row = _exec("SELECT login, password_hash FROM users WHERE user_id=%s", (user_id,), fetch="one")
    if not row or not verify_password(old, row["password_hash"]):
        raise AuthError("Текущий пароль неверен")
    _exec("UPDATE users SET password_hash=%s WHERE user_id=%s", (hash_password(new), user_id))
    log_event(row["login"], "PASSWORD_CHANGE", user_id=user_id)

def create_user(employee_id, login, password):
    _exec("""INSERT INTO users (employee_id, login, password_hash)
             VALUES (%s,%s,%s)""",
          (employee_id, login, hash_password(password)))

class LoginWindow(Tk):
    def __init__(self, on_success):
        super().__init__()
        self.on_success = on_success
        self.title("Авторизация")
        self.geometry("340x200")
        self.resizable(False, False)

        ttk.Label(self, text="Вход в АИС", font=("Segoe UI", 14, "bold")).pack(pady=10)

        f = ttk.Frame(self); f.pack(pady=5)
        ttk.Label(f, text="Логин:").grid(row=0, column=0, sticky="e", padx=5, pady=4)
        self.login_entry = ttk.Entry(f, width=22); self.login_entry.grid(row=0, column=1)
        ttk.Label(f, text="Пароль:").grid(row=1, column=0, sticky="e", padx=5, pady=4)
        self.pass_entry = ttk.Entry(f, width=22, show="*"); self.pass_entry.grid(row=1, column=1)

        ttk.Button(self, text="Войти", width=20, command=self._login).pack(pady=10)
        self.bind("<Return>", lambda e: self._login())

    def _login(self):
        try:
            session = authenticate(self.login_entry.get(), self.pass_entry.get())
            self.destroy()
            self.on_success(session)
        except AuthError as e:
            messagebox.showerror("Ошибка", str(e), parent=self)
            self.pass_entry.delete(0, END)

class LogWindow(Toplevel):
    def __init__(self, parent, session):
        super().__init__(parent)
        if session["role"] != "admin":
            messagebox.showerror("Доступ запрещён", "Только для администратора", parent=parent)
            self.destroy()
            return

        self.title("Журнал событий")
        self.geometry("800x450")

        top = ttk.Frame(self); top.pack(fill=X, padx=8, pady=6)
        ttk.Label(top, text="Тип:").pack(side=LEFT)
        self.event_var = ttk.Combobox(top, width=16, state="readonly",
            values=["", "LOGIN_SUCCESS", "LOGIN_FAIL", "LOGIN_LOCKED", "LOGOUT",
        "PASSWORD_CHANGE", "USER_BLOCKED", "USER_UNBLOCKED",
        "ACCOUNT_CREATED", "LOGIN_CHANGED", "ACCOUNT_DELETED"])
        self.event_var.pack(side=LEFT, padx=4)

        ttk.Label(top, text="Логин:").pack(side=LEFT)
        self.login_var = ttk.Entry(top, width=15); self.login_var.pack(side=LEFT, padx=4)

        ttk.Button(top, text="Фильтр", command=self.refresh).pack(side=LEFT, padx=6)

        cols = ("ID", "Время", "Логин", "Событие", "Детали")
        self.tree = ttk.Treeview(self, columns=cols, show="headings")
        for c, w in zip(cols, (50, 140, 100, 130, 350)):
            self.tree.heading(c, text=c); self.tree.column(c, width=w)
        self.tree.pack(fill=BOTH, expand=True, padx=8, pady=6)
        self.refresh()

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for r in get_logs(event_type=self.event_var.get() or None,
                          login=self.login_var.get() or None):
            self.tree.insert("", "end", values=(
                r["log_id"], r["created_at"].strftime("%d.%m.%Y %H:%M:%S"),
                r["login"], r["event_type"], r["details"] or ""))

from functools import wraps
from tkinter import messagebox

def require_role(*roles):
    def decorator(method):
        @wraps(method)
        def wrapper(self, *args, **kwargs):
            role = getattr(self, "session", {}).get("role")
            if role not in roles:
                messagebox.showerror("Доступ запрещён",
                                     "Недостаточно прав для этой операции",
                                     parent=self)
                return
            return method(self, *args, **kwargs)
        return wrapper
    return decorator

def get_users():
    return _exec("""
        SELECT u.user_id, u.login, u.is_active,
               u.failed_attempts, u.locked_until, u.last_login,
               e.surname || ' ' || e.name AS employee,
               e.role
        FROM users u
        LEFT JOIN employees e USING(employee_id)
        ORDER BY u.login
    """, fetch="all")

def admin_reset_password(user_id, new_password):
    row = _exec("SELECT login FROM users WHERE user_id=%s", (user_id,), fetch="one")
    _exec("""UPDATE users SET password_hash=%s, failed_attempts=0, locked_until=NULL
             WHERE user_id=%s""", (hash_password(new_password), user_id))
    if row:
        log_event(row["login"], "PASSWORD_CHANGE", user_id=user_id,
                  details="Сброс пароля администратором")

def set_user_active(user_id, active: bool):
    _exec("UPDATE users SET is_active=%s WHERE user_id=%s", (active, user_id))
    row = _exec("SELECT login FROM users WHERE user_id=%s", (user_id,), fetch="one")
    if row:
        log_event(row["login"], "USER_UNBLOCKED" if active else "USER_BLOCKED",
                  user_id=user_id)

def set_user_role(user_id, role: str):
    row = _exec("SELECT login FROM users WHERE user_id=%s", (user_id,), fetch="one")
    _exec("UPDATE users SET role=%s WHERE user_id=%s", (role, user_id))
    if row:
        log_event(row["login"], "ROLE_CHANGED", user_id=user_id,
                  details=f"новая роль: {role}")

def get_employees_without_account():
    return _exec("""
        SELECT e.employee_id,
               e.surname || ' ' || e.name AS employee,
               e.role
        FROM employees e
        LEFT JOIN users u USING(employee_id)
        WHERE u.user_id IS NULL
        ORDER BY e.surname
    """, fetch="all")

def create_account(employee_id, login, password):
    _exec("""INSERT INTO users (employee_id, login, password_hash)
             VALUES (%s,%s,%s)""",
          (employee_id, login, hash_password(password)))
    log_event(login, "ACCOUNT_CREATED", details=f"employee_id={employee_id}")

def update_login(user_id, new_login):
    row = _exec("SELECT login FROM users WHERE user_id=%s", (user_id,), fetch="one")
    old_login = row["login"]
    _exec("UPDATE users SET login=%s WHERE user_id=%s", (new_login, user_id))
    log_event(new_login, "LOGIN_CHANGED", user_id=user_id,
              details=f"{old_login} -> {new_login}")

def delete_account(user_id):
    row = _exec("SELECT login FROM users WHERE user_id=%s", (user_id,), fetch="one")
    _exec("DELETE FROM users WHERE user_id=%s", (user_id,))
    log_event(row["login"], "ACCOUNT_DELETED", details="Учётная запись удалена")