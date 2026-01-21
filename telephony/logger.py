import logging
import os
import sys
from logging.handlers import RotatingFileHandler

def setup_logger(name='telephony', log_dir='logs', log_file='application.log', debug=False):
    """
    Sets up a logger with both file and console handlers.
    
    Args:
        name: The name of the logger.
        log_dir: Directory to store log files.
        log_file: Name of the log file.
        debug: If True, set log level to DEBUG, otherwise INFO.
    """
    # Determine absolute path for logs relative to this file
    base_dir = os.path.dirname(os.path.abspath(__file__))
    log_dir_path = os.path.join(base_dir, log_dir)
    
    # Create logs directory if it doesn't exist
    if not os.path.exists(log_dir_path):
        os.makedirs(log_dir_path)
        
    logger = logging.getLogger(name)
    level = logging.DEBUG if debug else logging.INFO
    logger.setLevel(level)
    
    # Avoid adding handlers multiple times
    if logger.handlers:
        return logger

    # Formatter
    formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # File Handler (Rotating)
    file_path = os.path.join(log_dir_path, log_file)
    file_handler = RotatingFileHandler(
        file_path, maxBytes=10*1024*1024, backupCount=5, encoding='utf-8'
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # Console Handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    return logger
