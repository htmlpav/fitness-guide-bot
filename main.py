n = int(input())
s = []
for i in range(n):
    s.append(input())
for i in range(n):
    if s[i][0]!="а" and s[i][0]!="б" and s[i][0]!="в":
        print("NO")
        exit(0)

print("YES")