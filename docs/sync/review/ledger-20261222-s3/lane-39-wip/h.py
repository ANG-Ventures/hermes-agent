import sys,re
L=open(sys.argv[1]).read().split('\n');ctx=int(sys.argv[4]) if len(sys.argv)>4 else 4
a,b=int(sys.argv[2]),int(sys.argv[3]);n=0;i=0;last=-1
while i<len(L):
    if L[i].startswith('<<<<<<<'):
        n+=1;j=i
        while not L[j].startswith('>>>>>>>'): j+=1
        if a<=n<=b:
            print(f'=== H{n} @{i+1}');print('\n'.join(L[max(0,i-ctx):j+1+ctx]))
        i=j
    i+=1
