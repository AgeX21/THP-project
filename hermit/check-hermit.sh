for f in /sys/kernel/debug/hermit/*; do
    echo "===== $f ====="
    cat "$f"
done
