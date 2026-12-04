cat > app.py <<'EOF'
import re
import requests
import pandas as pd
import streamlit as st
import mysql.connector

OLLAMA_URL = "http://localhost:11434/api/generate"
MODEL = "llama3.2:3b"      # if too slow, try "llama3.2:1b"
MAX_ROWS = 100

st.set_page_config(page_title="Ask your Database", page_icon="🗄️", layout="wide")

# ---------------- Sidebar: MySQL connection ----------------
st.sidebar.header("MySQL connection")
host = st.sidebar.text_input("Host", "localhost")
user = st.sidebar.text_input("User", "root")
password = st.sidebar.text_input("Password", "root", type="password")


def connect(db=None):
    return mysql.connector.connect(
        host=host, user=user, password=password, database=db, connection_timeout=10
    )


try:
    c = connect()
    cur = c.cursor()
    cur.execute("SHOW DATABASES")
    system_dbs = {"information_schema", "mysql", "performance_schema", "sys"}
    dbs = [r[0] for r in cur.fetchall() if r[0] not in system_dbs]
    cur.close()
    c.close()
except Exception as e:
    st.error(f"Cannot connect to MySQL: {e}")
    st.stop()

if not dbs:
    st.warning("No user databases found on this MySQL server.")
    st.stop()

database = st.sidebar.selectbox("Database", dbs)


# ---------------- Read the existing schema ----------------
@st.cache_data(show_spinner=False)
def load_schema(_host, _user, _password, _db):
    conn = mysql.connector.connect(host=_host, user=_user, password=_password, database=_db)
    cur = conn.cursor(dictionary=True)
    cur.execute(
        """SELECT TABLE_NAME AS t, COLUMN_NAME AS c, DATA_TYPE AS d, COLUMN_KEY AS k
           FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s
           ORDER BY TABLE_NAME, ORDINAL_POSITION""", (_db,))
    tables = {}
    for r in cur.fetchall():
        tables.setdefault(r["t"], {"cols": [], "samples": {}, "fks": []})
        tables[r["t"]]["cols"].append((r["c"], r["d"], r["k"]))

    cur.execute(
        """SELECT TABLE_NAME AS t, COLUMN_NAME AS c, REFERENCED_TABLE_NAME AS rt,
                  REFERENCED_COLUMN_NAME AS rc
           FROM information_schema.KEY_COLUMN_USAGE
           WHERE TABLE_SCHEMA=%s AND REFERENCED_TABLE_NAME IS NOT NULL""", (_db,))
    for r in cur.fetchall():
        if r["t"] in tables:
            tables[r["t"]]["fks"].append(f'{r["t"]}.{r["c"]} -> {r["rt"]}.{r["rc"]}')

    # example values of short text columns (helps the AI use exact values, e.g. city names)
    for t, info in tables.items():
        for col, dtype, _k in info["cols"]:
            if dtype in ("varchar", "char", "enum"):
                try:
                    cur.execute(f"SELECT DISTINCT `{col}` AS v FROM `{t}` "
                                f"WHERE `{col}` IS NOT NULL LIMIT 11")
                    vals = [str(x["v"]) for x in cur.fetchall()]
                    if 0 < len(vals) <= 10:
                        info["samples"][col] = vals
                except Exception:
                    pass
    cur.close()
    conn.close()
    return tables


try:
    all_tables = load_schema(host, user, password, database)
except Exception as e:
    st.error(f"Could not read database structure: {e}")
    st.stop()

if not all_tables:
    st.warning(f"Database '{database}' has no tables.")
    st.stop()

selected = st.sidebar.multiselect(
    "Tables the AI can use", list(all_tables), default=list(all_tables)[:8]
)
if st.sidebar.button("Reload schema"):
    load_schema.clear()
    st.rerun()


def schema_text():
    lines = []
    for t in selected:
        info = all_tables[t]
        cols = ", ".join(f"{c} {d}{' PK' if k == 'PRI' else ''}" for c, d, k in info["cols"])
        lines.append(f"Table {t}({cols})")
        for col, vals in info["samples"].items():
            lines.append(f"  {t}.{col} values: {', '.join(vals)}")
    for t in selected:
        for fk in all_tables[t]["fks"]:
            lines.append(f"Foreign key: {fk}")
    return "\n".join(lines)


# ---------------- AI + safety + execution ----------------
def build_prompt(question):
    return f"""You are a MySQL expert. Convert the question into ONE valid MySQL SELECT query.

Database schema:
{schema_text()}

Rules:
- Output ONLY the SQL query. No explanation, no markdown, no backticks.
- Only SELECT. Never write INSERT, UPDATE, DELETE, DROP, ALTER, CREATE.
- Use table and column names exactly as written in the schema.
- Use JOINs through foreign keys when data is needed from several tables.
- Use the exact text values shown in the schema when filtering text.

Question: {question}
SQL query:"""


def ask_llm(prompt):
    r = requests.post(
        OLLAMA_URL,
        json={"model": MODEL, "prompt": prompt, "stream": False, "keep_alive": "30m",
              "options": {"temperature": 0, "num_predict": 250}},
        timeout=300,
    )
    r.raise_for_status()
    return r.json()["response"].strip()


BLOCKED = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|rename|call|into|"
    r"outfile|dumpfile|load_file|sleep|benchmark|information_schema|performance_schema|"
    r"mysql|sys)\b", re.IGNORECASE)
LITERAL = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.|\"\")*\"")


def clean_sql(raw):
    text = raw.replace("```sql", "").replace("```", "").strip()
    m = re.search(r"\b(select|with)\b", text, re.IGNORECASE)
    if m:
        text = text[m.start():]
    return text.split(";")[0].strip()


def validate(sql):
    probe = LITERAL.sub("''", sql)          # ignore quoted values like 'Update'
    if not re.match(r"^\s*(select|with)\b", probe, re.IGNORECASE):
        return False, "only SELECT queries are allowed"
    if ";" in probe or "--" in probe or "#" in probe or "/*" in probe:
        return False, "multiple statements or comments are not allowed"
    hit = BLOCKED.search(probe)
    if hit:
        return False, f"blocked keyword: {hit.group(1).upper()}"
    return True, "ok"


def add_limit(sql):
    if re.search(r"\blimit\b", LITERAL.sub("''", sql), re.IGNORECASE):
        return sql
    return f"{sql} LIMIT {MAX_ROWS}"


def run_sql(sql):
    conn = connect(database)
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SET SESSION TRANSACTION READ ONLY")   # extra safety net
        try:
            cur.execute("SET SESSION MAX_EXECUTION_TIME=15000")
        except Exception:
            pass
        cur.execute(sql)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def generate_safe_sql(prompt):
    sql = clean_sql(ask_llm(prompt))
    ok, why = validate(sql)
    if not ok:
        raise ValueError(f"Blocked for safety ({why}). Query was: {sql}")
    return add_limit(sql)


# ---------------- Main UI ----------------
st.title("🗄️ Ask your database a question")
st.caption(f"Connected to database: **{database}**  |  AI model: **{MODEL}** (running locally)")

with st.form("ask_form"):
    question = st.text_input(
        "What do you want to know?",
        placeholder="e.g. Show all customers from Chennai",
    )
    go = st.form_submit_button("Ask")

if go and question.strip():
    if not selected:
        st.error("Select at least one table in the sidebar.")
        st.stop()
    with st.spinner("AI is thinking... (the first question can take up to a minute)"):
        try:
            prompt = build_prompt(question.strip())
            sql = generate_safe_sql(prompt)
            try:
                rows = run_sql(sql)
            except Exception as first_error:
                # one automatic self-correction attempt
                retry = (prompt + f"\n{sql}\n\nThat query failed with this MySQL error:\n"
                         f"{first_error}\nWrite a corrected single SELECT query. "
                         "Output ONLY the SQL.\nSQL query:")
                sql = generate_safe_sql(retry)
                rows = run_sql(sql)
        except requests.exceptions.ConnectionError:
            st.error("Cannot reach Ollama. Run:  sudo systemctl start ollama")
            st.stop()
        except Exception as e:
            st.error(str(e))
            st.stop()

    st.subheader("Generated SQL")
    st.code(sql, language="sql")
    st.subheader(f"Result ({len(rows)} rows)")
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True)
    else:
        st.info("The query ran fine but returned no rows.")
EOF
