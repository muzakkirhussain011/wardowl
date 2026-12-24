# The OSS-Fuzz Python builder, pinned by digest. ClusterFuzzLite builds fuzz/*_fuzzer.py with it.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:4eb7e47dca99e8881aeb3c35d54b50bdf8c44f38403ac21e4c11a3fa9b6201ef
COPY . $SRC/wardowl
WORKDIR $SRC/wardowl
COPY .clusterfuzzlite/build.sh $SRC/
