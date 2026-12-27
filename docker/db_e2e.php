<?php
// E2E Docker override for aquariumcontrol-api/db.php.
// Mounted read-only over /var/www/html/db.php so api.php and test_reset_db.php
// connect directly to the isolated Docker Compose MariaDB service.

$host = getenv('DB_HOST') ?: 'mariadb';
$db_user = getenv('DB_USER') ?: 'aquarium';
$db_pass = getenv('DB_PASS') ?: '4w4umx7AzdAwCXi7';
$db_name = getenv('DB_NAME') ?: 'aquarium';

$conn = new mysqli($host, $db_user, $db_pass, $db_name);

if ($conn->connect_error) {
    http_response_code(500);
    header('Content-Type: application/json');
    echo json_encode(["error" => "Database connection failed: " . $conn->connect_error]);
    exit();
}

$conn->set_charset("utf8mb4");
?>
