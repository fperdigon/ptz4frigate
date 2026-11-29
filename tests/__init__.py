import os

# The suite is many small image operations; extra worker threads only add scheduling overhead.
for _name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_name, '1')
try:  # the proxy-only tests also run where OpenCV is not installed
    import cv2
    cv2.setNumThreads(0)
    cv2.ocl.setUseOpenCL(False)
except ImportError:
    pass
