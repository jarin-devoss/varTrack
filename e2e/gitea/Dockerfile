FROM gitea/gitea:28.5@sha256:619803f3608fee9d3689e7747343f09ca341230a0c32122740802609b097fa3d

# Override the gitea s6 run script so that gitea web is started in the
# background first, admin user is created once the DB is ready, and then
# the process is adopted (wait) so Docker sees a long-lived foreground PID.
COPY gitea-run.sh /etc/s6/gitea/run
RUN sed -i 's/\r$//' /etc/s6/gitea/run && chmod +x /etc/s6/gitea/run
