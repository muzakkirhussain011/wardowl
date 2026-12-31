# The OSS-Fuzz Python builder, pinned by digest. ClusterFuzzLite builds fuzz/*_fuzzer.py with it.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:3644bf12da09a918fcbb3aacfc55e137300169cac657a1e33be3008fa4787ccc
COPY . $SRC/wardowl
WORKDIR $SRC/wardowl
COPY .clusterfuzzlite/build.sh $SRC/
