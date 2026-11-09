sudo ./disable-smt.sh
sudo ./set-cpu-preference.sh
sudo ./disable-cpu-irq.sh
# sudo ./setup-nullblk.sh
sudo ./manage-khugepaged.sh disable
sudo ./setup-cgroup.sh

sudo ./verify-environment-setup.sh --cpus 0-7