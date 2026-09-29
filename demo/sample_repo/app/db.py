import psycopg2


class OrderStore:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._conn = None

    def connect(self):
        self._conn = psycopg2.connect(self.dsn)
        return self._conn

    def query(self, sql: str, *params):
        conn = self._conn or self.connect()
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchone()

    def save(self, order):
        conn = self._conn or self.connect()
        cur = conn.cursor()
        cur.execute("INSERT INTO orders VALUES (%s)", (order,))
        conn.commit()
