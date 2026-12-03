# dissect-disk-layout-auto

Installs one `.pth` file that imports `dissect_layout.layout_loader` when Python starts,
so every dissect tool in the environment opens a folder of disk images as one machine
without `--plugin-path` or `DISSECT_PLUGINS`. It is opt-in: install it only in an
environment where that is wanted, and uninstall it to switch it off.
