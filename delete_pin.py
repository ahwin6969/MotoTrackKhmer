import sqlite3

conn = sqlite3.connect("tada_rider_map.db")
cur = conn.cursor()

cur.execute("DELETE FROM locations WHERE id = 5 AND user_id = 8070627755")
conn.commit()

print("Successfully deleted pin! Rows affected:", cur.rowcount)
conn.close()