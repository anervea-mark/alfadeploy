pipeline {
    agent any
 
    environment {
        COMPOSE_PROJECT_NAME = "Anervea-innovation-mcp"
    }
 
    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }
 
        stage('Stop & Remove Previous Containers') {
            steps {
                script {
                    sh '''
                        docker-compose down || true
                    '''
                }
            }
        }
 
        stage('Build & Start Services') {
            steps {
                script {
                    sh '''
                        docker-compose up -d --build
                    '''
                }
            }
        }
 
 
        stage('Post-deployment Check') {
            steps {
                script {
                    sh '''
                        docker-compose ps
                    '''
                }
            }
        }
 
        stage('Cleanup Unused Docker Resources') {
            steps {
                script {
                    // Remove unused containers, networks, images, and build cache
                    sh "docker system prune -f"
                }
            }
        }
    }
 
    post {
        failure {
            echo 'Build failed!'
        }
        success {
            echo 'Deployed successfully!'
        }
    }
}
