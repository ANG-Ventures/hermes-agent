bash ../imp.sh "$@" | cut -c1-230 | awk '{f=$1" "$2; $1="";$2=""; if(!($0 in s)){s[$0]=f} n[$0]++} END{for(k in n) print n[k],s[k],k}' | sort -rn | head -40
