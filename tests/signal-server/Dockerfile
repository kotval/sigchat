# Flatline's Whisper service from https://github.com/kotval/flatline-whisper-service, branch
# device-linking, which switches the linking of devices back on. Only the class that the branch
# changes is compiled, against the classes of the image published for the commit before it.
# server.sh fetches the source and passes it as the build context.
FROM ghcr.io/mollyim/flatline-whisper-service:main@sha256:01db55a67c6714cc1e77d711e0a3549967764dddfc1eadf8f9d69bedda09c47e AS published

FROM eclipse-temurin:24-jdk@sha256:7493205ffe6caa8074fa8a06a276bb1c5ac41d3dd0fd43a0db66d7f776e80b3e AS build
COPY --from=published /app /app
WORKDIR /src
COPY org/whispersystems/textsecuregcm/WhisperServerService.java .
# The server drops a WebSocket that is silent for 60 or 90 seconds. An emulated device (tests/chat) lives
# slower than that, and its keepalives come too late.
RUN sed -i -E '/new WebSocketEnvironment<>/,/;/ s/Duration\.ofMillis\([0-9]+\)/Duration.ofMinutes(10)/' \
      WhisperServerService.java && [ "$(grep -c 'Duration.ofMinutes(10));' WhisperServerService.java)" -ge 2 ]
RUN javac -proc:none -nowarn -d out -cp '/app/classes:/app/libs/*' WhisperServerService.java

FROM published
COPY --from=build /src/out/ /app/classes/
