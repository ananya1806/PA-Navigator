FROM node:22-alpine
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY server.js evaluate.js FHIRHelpers-4.0.1.json ./
USER node
ENV CQL_HOST=0.0.0.0 CQL_PORT=8090
EXPOSE 8090
CMD ["node", "server.js"]
