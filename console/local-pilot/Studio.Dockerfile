# Local pilot base has the pinned linux/arm64 pachctl client and Python 3.12.
FROM pam-console-relay:pilot-1
COPY --chmod=0644 pach_harness/*.py /app/pach_harness/
USER 1000:1000
CMD ["python3","-B","-S","-m","pach_harness.studio_server"]
