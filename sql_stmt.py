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

# 3. Добавляем тестовые данные
cursor.executemany(
    "INSERT INTO users (name, age) VALUES (?, ?)",
    [("Иван", 25), ("Мария", 17), ("Пётр", 30)],
)
conn.commit()

# 4. Делаем запрос (например, выбираем всех, кто старше 18 лет)
cursor.execute("SELECT * FROM users WHERE age > ?", (18,))
results = cursor.fetchall()

# 5. Выводим результат
for row in results:
    print(row)

# 6. Закрываем соединение
conn.close()