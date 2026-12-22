# Reuse the Rust receiver's Debian toolchain and runtime for the same native ABI.
FROM rust:1.100.1-trixie@sha256:d8efef4176c256ac3b3a94cb964ce570e37906df5a818b4e8a0993a886b5932f AS dependencies
WORKDIR /build
ARG TARGETARCH
RUN <<'BUILD'
set -eu
case "$TARGETARCH" in
    amd64) arch=x86_64; digest=0a00a79ae6bf9f829d9b88a9b1a770db7a5d6fc188cc18cdec698916ec9c257a ;;
    arm64) arch=aarch64; digest=293b43e1be5c99147cdbe5eac3b217991df9da70657f45f04bf017d809faf553 ;;
    *) echo "Unsupported architecture: $TARGETARCH" >&2; exit 1 ;;
esac
fetch() {
    curl -fsSL --retry 3 --max-time 180 "$1" -o source.tar.gz
    echo "$2  source.tar.gz" | sha256sum -c -
    mkdir "$3"
    tar -xzf source.tar.gz --strip-components=1 -C "$3"
    rm source.tar.gz
}
fetch "https://github.com/Kitware/CMake/releases/download/v4.5.2/cmake-4.5.2-linux-$arch.tar.gz" "$digest" cmake
fetch https://codeload.github.com/h2o/h2o/tar.gz/52a347613224200d184b8272815bc5fa8cdd5878 \
    78552fda13db5afa80aee17144b2ce6052f00e8cb21d705bd22ec6bcf41addd1 h2o
# yyjson 0.13.0 and librdkafka 2.16.0
fetch https://codeload.github.com/ibireme/yyjson/tar.gz/6447536015f3d600f3d65323b10976103b337ca7 \
    13d53411c9d818836a2dc0b3f4be40c34ee4e0fcd21ff903e0aebbfd52e9e08d yyjson
fetch https://codeload.github.com/confluentinc/librdkafka/tar.gz/c6c9973cf1b25394c58e0cade13a36f386856f77 \
    72eb5f92c77381e17216613c67cc064029483bc85af79dc11de39e98834e1876 librdkafka
BUILD

RUN --network=none <<'BUILD'
set -eu
export PATH="/build/cmake/bin:$PATH"
cmake -S h2o -B h2o-build -DCMAKE_BUILD_TYPE=Release -DDISABLE_LIBUV=ON \
    -DWITH_MRUBY=OFF -DWITH_BROTLI=OFF -DWITH_ZSTD=OFF -DWITH_DTRACE=OFF \
    -DWITH_FUSION=OFF -DWITH_KTLS=OFF -DWITH_IO_URING=OFF -DWITH_AEGIS=OFF
cmake --build h2o-build --target libh2o-evloop -j 4
cp -R h2o/include/. h2o/deps/picotls/include/. h2o/deps/quicly/include/. /usr/local/include/
cp h2o-build/libh2o-evloop.a /usr/local/lib/
cmake -S librdkafka -B kafka-build -DCMAKE_BUILD_TYPE=Release -DRDKAFKA_BUILD_STATIC=ON \
    -DRDKAFKA_BUILD_TESTS=OFF -DRDKAFKA_BUILD_EXAMPLES=OFF -DWITH_CURL=OFF -DWITH_ZSTD=OFF \
    -DWITH_SSL=OFF -DWITH_SASL=OFF -DWITH_PLUGINS=OFF -DENABLE_LZ4_EXT=OFF
cmake --build kafka-build --target rdkafka -j 4
install -Dm644 librdkafka/src/rdkafka.h /usr/local/include/librdkafka/rdkafka.h
cp kafka-build/src/librdkafka.a /usr/local/lib/
cc -O3 -c yyjson/src/yyjson.c -o yyjson.o
ar rcs /usr/local/lib/libyyjson.a yyjson.o
cp yyjson/src/yyjson.h /usr/local/include/
mkdir /licenses
cp --parents h2o/LICENSE yyjson/LICENSE librdkafka/LICENSES.txt h2o/deps/hiredis/COPYING h2o/deps/yaml/License \
    h2o/deps/libyrmcds/COPYING h2o/deps/quicly/LICENSE h2o/deps/picotls/deps/cifra/COPYING /licenses
# These bundled libraries carry their notices in source headers.
cd h2o/deps
for file in cloexec/cloexec.c golombset/golombset.h klib/khash.h libgkc/gkc.c picohttpparser/picohttpparser.c \
    picotls/lib/picotls.c picotls/lib/hpke.c picotls/lib/pembase64.c picotls/lib/cifra/random.c yoml/yoml.h; do
    echo "$file"
    sed '/\*\//q' "$file"
done > /licenses/h2o/NOTICES
BUILD

FROM dependencies AS builder
WORKDIR /src
COPY *.c *.h ./
RUN --network=none cc -std=gnu11 -O3 -Wall -Wextra -DH2O_USE_LIBUV=0 -DQUICLY_USE_TRACER=1 \
    *.c -o /c-h2o-receiver -Wl,--strip-debug -lh2o-evloop -lyyjson -lrdkafka -lssl -lcrypto -lz -ldl -lm -pthread

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
WORKDIR /app
COPY --from=builder /c-h2o-receiver /app/c-h2o-receiver
COPY --from=dependencies /licenses/ /app/licenses/
EXPOSE 8080
ENTRYPOINT ["/app/c-h2o-receiver"]
