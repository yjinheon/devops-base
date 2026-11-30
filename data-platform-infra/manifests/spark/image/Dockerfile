# syntax=docker/dockerfile:1.7
# Spark + Celeborn client. 공식 이미지에 client jar 1개만 더한다(P3).
# 빌드: ./build.sh  (태그 spark:<spark>-celeborn-<celeborn>)
ARG SPARK_IMAGE=apache/spark:3.5.9-scala2.12-java17-python3-ubuntu
FROM ${SPARK_IMAGE}

# sha256 은 Maven Central 의 .sha1(2ed48763…) 과 대조한 jar 에서 계산했다. 값이 다르면 빌드가 실패한다.
ADD --chmod=644 \
    --checksum=sha256:edf9e0576f0abdd9ed7efcafaaa32b4b23e5041e572849819ed6a4ca30d913e7 \
    https://repo1.maven.org/maven2/org/apache/celeborn/celeborn-client-spark-3-shaded_2.12/0.7.0/celeborn-client-spark-3-shaded_2.12-0.7.0.jar \
    /opt/spark/jars/
