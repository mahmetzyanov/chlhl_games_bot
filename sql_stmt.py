import sqlite3

# 1. Подключаемся к базе данных (если файла нет, он создастся автоматически)
conn = sqlite3.connect('my_database.db')
cursor = conn.cursor()

# 2. Создаем тестовую таблицу (выполняется один раз)
cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        name TEXT,
        age INTEGER
    )
''')
conn.commit()

# 3. Делаем запрос (например, выбираем всех, кто старше 18 лет)
cursor.execute("SELECT * FROM users WHERE age > ?", (18,))
results = cursor.fetchall()

# 4. Выводим результат
for row in results:
    print(row)

# 5. Закрываем соединение
conn.close()