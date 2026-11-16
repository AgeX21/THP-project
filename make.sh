SRC=~/THP-project/hermit/linux-5.14-rc5
GOOD=~/THP-project/hermit-build              # your existing build dir (leave as is)
DBG=~/THP-project/hermit-build-dbg           # new dir for the debug kernel

mkdir -p $DBG
cp $GOOD/.config $DBG/.config    # start from the config you already use
# (or: cp $SRC/config $DBG/.config)

cd $SRC
scripts/config --file $DBG/.config \
  -e DEBUG_KERNEL -e DEBUG_VM -e PROVE_LOCKING \
  -e KASAN -e KASAN_GENERIC -e KASAN_INLINE
make O=$DBG olddefconfig
grep -E "^CONFIG_(DEBUG_VM|PROVE_LOCKING|KASAN)=" $DBG/.config   # all =y

make -j32 LOCALVERSION=-hermit-dbg O=$DBG
cd $DBG
sudo make -j32 INSTALL_MOD_STRIP=1 modules_install LOCALVERSION=-hermit-dbg
sudo make install LOCALVERSION=-hermit-dbg
sudo update-grub
