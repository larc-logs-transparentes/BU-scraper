FROM mongo:4.4.6

COPY restore.sh /docker-entrypoint-initdb.d/restore.sh
COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /docker-entrypoint-initdb.d/restore.sh /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["mongod"]