from sys import stdin

a = []

for line in stdin:
    s = line.split()  # Разделяем строку на отдельные элементы (токены)
    for num_str in s:  # Проходим по каждому элементу в строке
        a.append(int(num_str))  # Превращаем в число и добавляем в список

print(sum(a))
